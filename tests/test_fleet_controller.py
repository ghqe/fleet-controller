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


if __name__ == "__main__":
    unittest.main()
