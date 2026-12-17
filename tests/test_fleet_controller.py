import importlib.util
import json
import os
import stat
import tempfile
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
        fc.maybe_alert(self.cfg, {}, {"accounts": list(accounts)}, self.path, 0.1)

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


if __name__ == "__main__":
    unittest.main()
