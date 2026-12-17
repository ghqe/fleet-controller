import importlib.util
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fleet_controller", ROOT / "fleet_controller.py")
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)


class ConfigTests(unittest.TestCase):
    def test_load_config_and_redaction(self):
        cfg = {
            "interval_seconds": 60,
            "billing_cache_seconds": 3600,
            "users": [{
                "name": "HK-CDT1", "ak": "AK", "sk": "SK",
                "region": "cn-hongkong", "instance_id": "i-1",
                "traffic_limit_gb": 188,
                "billing": {"enabled": True, "endpoint": "business.aliyuncs.com",
                             "region": "cn-hangzhou", "currency_code": "USD",
                             "currency_symbol": "$"},
            }],
        }
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            Path(p).write_text(json.dumps(cfg), encoding="utf-8")
            loaded = fc.load_config(p)
        self.assertEqual(len(loaded["users"]), 1)
        self.assertEqual(loaded["users"][0]["name"], "HK-CDT1")
        self.assertEqual(fc.redact("AK/SK failed", loaded["users"][0]), "***/*** failed")

    def test_missing_required_field_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            Path(p).write_text(json.dumps({"users": [{"name": "x"}]}), encoding="utf-8")
            with self.assertRaises(fc.ConfigError):
                fc.load_config(p)

    def test_notification_mode_loaded_and_validated(self):
        base = {
            "interval_seconds": 60,
            "billing_cache_seconds": 3600,
            "users": [{
                "name": "HK-CDT1", "ak": "AK", "sk": "SK",
                "region": "cn-hongkong", "instance_id": "i-1",
                "traffic_limit_gb": 188, "billing": {},
            }],
        }
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.json")
            Path(p).write_text(json.dumps(dict(base, notification_mode="errors")), encoding="utf-8")
            self.assertEqual(fc.load_config(p)["notification_mode"], "errors")
            Path(p).write_text(json.dumps(base), encoding="utf-8")
            self.assertEqual(fc.load_config(p)["notification_mode"], "events")
            Path(p).write_text(json.dumps(dict(base, notification_mode="loud")), encoding="utf-8")
            with self.assertRaises(fc.ConfigError):
                fc.load_config(p)


class StateTests(unittest.TestCase):
    def test_write_state_mode(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "fleet-state.json")
            fc.write_state(p, {"version": 1, "accounts": []})
            self.assertEqual(json.loads(Path(p).read_text(encoding="utf-8"))["version"], 1)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_previous_bill(self):
        state = {"accounts": [{"name": "HK-CDT1", "billing": {"amount": 0.13}}]}
        self.assertEqual(fc.previous_bill(state, "HK-CDT1")["amount"], 0.13)
        self.assertIsNone(fc.previous_bill(state, "missing"))


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "fleet-alert-state.json")
        self.outbox = os.path.join(self.tmp.name, "fleet-outbox.json")
        self.sent = []
        self.orig_send = fc.send_telegram
        fc.send_telegram = lambda cfg, text: self.sent.append(text) or True
        self.cfg = {"telegram": {"enabled": True}, "interval_seconds": 70}

    def tearDown(self):
        fc.send_telegram = self.orig_send
        self.tmp.cleanup()

    def acct(self, name="HK-CDT1", status="Running", pct=5.0, error=None):
        a = {
            "name": name, "status": status, "public_ip": "1.2.3.4",
            "traffic_gb": 9.4, "traffic_percent": pct,
            "billing": {"amount": 0.2}, "bill_projected": 0.3,
            "bill_threshold": 0.5, "bill_currency_symbol": "$",
        }
        if error:
            a["status_error"] = error
        return a

    def alert(self, *accounts):
        fc.maybe_alert(self.cfg, {}, {"accounts": list(accounts)}, self.path, 0.1, self.outbox)
        fc.flush_outbox(self.cfg, self.outbox)

    def test_transient_error_flap_is_silent(self):
        self.alert(self.acct())
        self.alert(self.acct(status="Unknown", pct=None, error="timeout"))
        self.alert(self.acct())
        self.assertEqual(self.sent, [])

    def test_error_needs_three_consecutive_cycles_and_recovery_two(self):
        self.alert(self.acct())
        self.alert(self.acct(status="Unknown", pct=None, error="timeout"))
        self.alert(self.acct(status="Unknown", pct=None, error="timeout"))
        self.assertEqual(self.sent, [])
        self.alert(self.acct(status="Unknown", pct=None, error="timeout"))
        self.assertEqual(len(self.sent), 1)
        # one clean cycle is not enough for recovery
        self.alert(self.acct())
        self.assertEqual(len(self.sent), 1)
        self.alert(self.acct())
        self.assertEqual(len(self.sent), 2)

    def test_status_transition_still_sends_immediately(self):
        self.alert(self.acct())
        self.alert(self.acct(status="Stopped"))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("⚫ Stopped", self.sent[0])

    def test_repeat_error_within_cooldown_suppressed(self):
        self.alert(self.acct())
        for _ in range(3):
            self.alert(self.acct(status="Unknown", pct=None, error="429"))
        self.assertEqual(len(self.sent), 1)
        self.alert(self.acct())
        self.alert(self.acct())
        self.assertEqual(len(self.sent), 2)
        # error again right away: cooldown suppresses the repeated alert
        for _ in range(3):
            self.alert(self.acct(status="Unknown", pct=None, error="429"))
        self.assertEqual(len(self.sent), 2)

    def test_errors_mode_suppresses_status_and_traffic_events(self):
        self.cfg["notification_mode"] = "errors"
        self.alert(self.acct())
        self.alert(self.acct(status="Stopped"))
        self.alert(self.acct(status="Stopped", pct=85.0))
        self.assertEqual(self.sent, [])
        for _ in range(3):
            self.alert(self.acct(status="Unknown", pct=None, error="429"))
        self.assertEqual(len(self.sent), 1)


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "fleet-outbox.json")
        self.cfg = {"telegram": {"enabled": True}}
        self.orig_send = fc.send_telegram
        self.sent = []
        fc.send_telegram = lambda cfg, text: self.sent.append(text) or True

    def tearDown(self):
        fc.send_telegram = self.orig_send
        self.tmp.cleanup()

    def test_enqueue_dedupes_and_persists(self):
        self.assertTrue(fc.enqueue_notification(self.path, "id1", "hello", now=100))
        self.assertFalse(fc.enqueue_notification(self.path, "id1", "hello", now=101))
        box = fc.load_outbox(self.path)
        self.assertEqual(len(box["pending"]), 1)
        self.assertEqual(box["pending"][0]["text"], "hello")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_flush_retries_with_backoff_and_dedupe_after_send(self):
        self.assertTrue(fc.enqueue_notification(self.path, "id1", "hello", now=100))
        fc.send_telegram = lambda cfg, text: False
        r = fc.flush_outbox(self.cfg, self.path, now=100)
        self.assertEqual(r, {"sent": 0, "failed": 1, "pending": 1})
        box = fc.load_outbox(self.path)
        item = box["pending"][0]
        self.assertEqual(item["attempts"], 1)
        self.assertGreater(item["next_attempt_at"], 100)
        # not due yet -> no attempt
        r = fc.flush_outbox(self.cfg, self.path, now=item["next_attempt_at"] - 1)
        self.assertEqual(r, {"sent": 0, "failed": 0, "pending": 1})
        # due and send succeeds -> moved to sent, dedupe by id across reloads
        fc.send_telegram = lambda cfg, text: self.sent.append(text) or True
        r = fc.flush_outbox(self.cfg, self.path, now=item["next_attempt_at"])
        self.assertEqual(r, {"sent": 1, "failed": 0, "pending": 0})
        self.assertEqual(self.sent, ["hello"])
        box = fc.load_outbox(self.path)
        self.assertIn("id1", box["sent"])
        self.assertFalse(fc.enqueue_notification(self.path, "id1", "hello", now=999))

    def test_maybe_alert_survives_send_failure_and_retries_later(self):
        acct = {
            "name": "HK-CDT1", "status": "Running", "public_ip": "1.2.3.4",
            "traffic_gb": 9.4, "traffic_percent": 5.0, "billing": {"amount": 0.2},
            "bill_projected": 0.3, "bill_threshold": 0.5, "bill_currency_symbol": "$",
        }
        alert_path = os.path.join(self.tmp.name, "fleet-alert-state.json")
        fc.maybe_alert(self.cfg, {}, {"accounts": [acct]}, alert_path, 0.1, self.path)
        fc.flush_outbox(self.cfg, self.path)  # seed
        self.assertEqual(fc.load_outbox(self.path)["pending"], [])
        fc.send_telegram = lambda cfg, text: False
        stopped = dict(acct, status="Stopped")
        fc.maybe_alert(self.cfg, {}, {"accounts": [stopped]}, alert_path, 0.1, self.path)
        r = fc.flush_outbox(self.cfg, self.path)
        self.assertEqual(r["failed"], 1)
        self.assertEqual(r["pending"], 1)
        box = fc.load_outbox(self.path)
        due = box["pending"][0]["next_attempt_at"]
        fc.send_telegram = lambda cfg, text: self.sent.append(text) or True
        r = fc.flush_outbox(self.cfg, self.path, now=due)
        self.assertEqual(r, {"sent": 1, "failed": 0, "pending": 0})
        self.assertEqual(len(self.sent), 1)


class StatePreservationTests(unittest.TestCase):
    def test_error_cycles_keep_previous_valid_state(self):
        user = {"name": "HK-CDT1", "instance_id": "i-1", "region": "cn-hongkong",
                "site": "HK", "traffic_limit_gb": 188,
                "billing": {"enabled": True, "endpoint": "business.aliyuncs.com",
                            "region": "cn-hangzhou", "currency_code": "USD",
                            "currency_symbol": "$"}}
        cfg = {"interval_seconds": 60, "billing_cache_seconds": 3600, "users": [user]}
        prev = {"accounts": [{
            "name": "HK-CDT1", "status": "Running", "public_ip": "47.243.7.242",
            "instance_type": "ecs.t6", "traffic_gb": 12.5, "traffic_percent": 6.65,
            "billing": {"amount": 0.22, "checked_epoch": int(time.time()) - 4000,
                        "billing_cycle": time.strftime("%Y-%m")},
        }]}
        orig = (fc.fetch_instance, fc.fetch_traffic_gb, fc.fetch_bill)

        def boom(user):
            raise TimeoutError("read timed out")

        fc.fetch_instance = fc.fetch_traffic_gb = fc.fetch_bill = boom
        try:
            state = fc.collect(cfg, prev, {"HK-CDT1": False}, {})
        finally:
            fc.fetch_instance, fc.fetch_traffic_gb, fc.fetch_bill = orig
        row = state["accounts"][0]
        self.assertEqual(row["status"], "Running")
        self.assertTrue(row["status_stale"])
        self.assertTrue(row["status_error"])
        self.assertEqual(row["traffic_gb"], 12.5)
        self.assertTrue(row["traffic_stale"])
        self.assertTrue(row["traffic_error"])
        self.assertEqual(row["billing"]["amount"], 0.22)
        self.assertTrue(row["billing_stale"])
        self.assertTrue(row["billing_error"])


class RetryTests(unittest.TestCase):
    def test_retryable_error_classification(self):
        self.assertTrue(fc.is_retryable_aliyun_error(TimeoutError("read timed out")))
        self.assertTrue(fc.is_retryable_aliyun_error(
            RuntimeError("ServerException:HTTP Status: 429 Error:Throttling")))
        self.assertTrue(fc.is_retryable_aliyun_error(
            RuntimeError("ServerException:HTTP Status: 503 Error:ServiceUnavailable")))
        self.assertFalse(fc.is_retryable_aliyun_error(
            RuntimeError("InvalidAccessKeyId.NotFound")))

    def test_call_with_retry_recovers_after_two_transient_failures(self):
        calls = []
        old_sleep = fc.time.sleep
        fc.time.sleep = lambda s: None
        try:
            def flaky():
                calls.append(1)
                if len(calls) < 3:
                    raise TimeoutError("read timed out")
                return "ok"
            self.assertEqual(fc._call_with_retry(
                {"name": "HK-CDT1", "ak": "AK", "sk": "SK"}, "test", flaky), "ok")
        finally:
            fc.time.sleep = old_sleep
        self.assertEqual(len(calls), 3)


class PausedPollingTests(unittest.TestCase):
    def test_paused_skips_traffic_and_billing_api(self):
        calls = []
        orig = (fc.fetch_instance, fc.fetch_traffic_gb, fc.fetch_bill)

        def fake_inst(user):
            calls.append(("inst", user["name"]))
            return {"status": "Stopped", "public_ip": "", "instance_type": ""}

        def fake_tr(user):
            calls.append(("tr", user["name"]))
            return 1.0

        def fake_bill(user):
            calls.append(("bill", user["name"]))
            return {"amount": 0.1, "checked_epoch": int(time.time()),
                    "billing_cycle": time.strftime("%Y-%m")}

        def user(name):
            return {"name": name, "instance_id": "i-" + name, "region": "cn-hongkong",
                    "site": "HK", "traffic_limit_gb": 188,
                    "billing": {"enabled": True, "endpoint": "business.aliyuncs.com",
                                "region": "cn-hangzhou", "currency_code": "USD",
                                "currency_symbol": "$"}}

        fc.fetch_instance, fc.fetch_traffic_gb, fc.fetch_bill = fake_inst, fake_tr, fake_bill
        try:
            cfg = {"interval_seconds": 60, "billing_cache_seconds": 3600,
                   "users": [user("A"), user("P")]}
            prev = {"accounts": [{
                "name": "P", "traffic_gb": 5.25, "traffic_percent": 2.79,
                "billing": {"amount": 0.2, "checked_epoch": int(time.time()),
                            "billing_cycle": time.strftime("%Y-%m")},
            }]}
            state = fc.collect(cfg, prev, {"A": False, "P": True}, {})
        finally:
            fc.fetch_instance, fc.fetch_traffic_gb, fc.fetch_bill = orig
        self.assertIn(("tr", "A"), calls)
        self.assertNotIn(("tr", "P"), calls)
        self.assertNotIn(("bill", "P"), calls)
        p_row = next(a for a in state["accounts"] if a["name"] == "P")
        self.assertEqual(p_row["traffic_gb"], 5.25)
        self.assertTrue(p_row["paused"])


if __name__ == "__main__":
    unittest.main()
