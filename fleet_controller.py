#!/usr/bin/env python3
"""Read-only Aliyun ECS/CDT fleet collector.

Phase 1 of replacing aliyun-guard: poll instance status, account-level CDT
traffic, and per-instance bills, then write one atomic JSON state file. This
program never starts/stops instances and never writes the input config.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import signal
import sys
import time
import warnings
from typing import Any

warnings.filterwarnings("ignore", message=".*SNI.*")

try:
    from aliyunsdkcore.client import AcsClient
    from aliyunsdkcore.request import CommonRequest
    from aliyunsdkecs.request.v20140526.DescribeInstancesRequest import DescribeInstancesRequest
except ImportError as exc:  # pragma: no cover - exercised on deployment
    print("missing Aliyun SDK: install requirements.txt (%s)" % exc, file=sys.stderr)
    raise SystemExit(2)

LOG = logging.getLogger("fleet-controller")
STATE_VERSION = 1
STOP = False


class ConfigError(ValueError):
    pass


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def load_config(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ConfigError("config must be a JSON object")
    users = raw.get("users")
    if not isinstance(users, list) or not users:
        raise ConfigError("config.users must be a non-empty list")
    norm = []
    for u in users:
        if not isinstance(u, dict):
            raise ConfigError("each user must be an object")
        name = str(u.get("name") or "").strip()
        ak = str(u.get("ak") or "").strip()
        sk = str(u.get("sk") or "").strip()
        region = str(u.get("region") or "").strip()
        iid = str(u.get("instance_id") or "").strip()
        if not all((name, ak, sk, region, iid)):
            raise ConfigError("user requires name/ak/sk/region/instance_id")
        billing = u.get("billing") if isinstance(u.get("billing"), dict) else {}
        norm.append({
            "name": name,
            "ak": ak,
            "sk": sk,
            "region": region,
            "instance_id": iid,
            "traffic_limit_gb": float(u.get("traffic_limit_gb") or 0) or None,
            "site": str(u.get("site") or ""),
            "billing": {
                "enabled": bool(billing.get("enabled", True)),
                "endpoint": str(billing.get("endpoint") or "").strip(),
                "region": str(billing.get("region") or "").strip(),
                "currency_code": str(billing.get("currency_code") or ""),
                "currency_symbol": str(billing.get("currency_symbol") or ""),
            },
        })
    interval = int(raw.get("interval_seconds") or 60)
    cache = int(raw.get("billing_cache_seconds") or 3600)
    if interval < 10:
        raise ConfigError("interval_seconds must be >= 10")
    if cache < 300:
        raise ConfigError("billing_cache_seconds must be >= 300")
    return {"interval_seconds": interval, "billing_cache_seconds": cache, "users": norm}


def make_client(user: dict[str, Any], region: str | None = None) -> AcsClient:
    return AcsClient(user["ak"], user["sk"], region or user["region"])


def redact(value: Any, user: dict[str, Any]) -> str:
    text = str(value)
    for secret in (user.get("ak"), user.get("sk")):
        if secret:
            text = text.replace(str(secret), "***")
    return text[:500]


def fetch_status(user: dict[str, Any]) -> str:
    req = DescribeInstancesRequest()
    req.set_protocol_type("https")
    req.set_accept_format("json")
    req.set_InstanceIds(json.dumps([user["instance_id"]]))
    data = json.loads(make_client(user).do_action_with_exception(req).decode("utf-8"))
    instances = data.get("Instances", {}).get("Instance", [])
    if not instances:
        raise RuntimeError("instance not found")
    return str(instances[0].get("Status") or "Unknown")


def fetch_traffic_gb(user: dict[str, Any]) -> float:
    req = CommonRequest()
    req.set_protocol_type("https")
    req.set_accept_format("json")
    req.set_method("POST")
    req.set_domain("cdt.aliyuncs.com")
    req.set_version("2021-08-13")
    req.set_action_name("ListCdtInternetTraffic")
    data = json.loads(make_client(user, "cn-hangzhou").do_action_with_exception(req).decode("utf-8"))
    details = data.get("TrafficDetails") or []
    total = sum(float(item.get("Traffic", 0) or 0) for item in details if isinstance(item, dict))
    return round(total / (1024.0 ** 3), 6)


def fetch_bill(user: dict[str, Any]) -> dict[str, Any] | None:
    billing = user["billing"]
    if not billing.get("enabled") or not billing.get("endpoint") or not billing.get("region"):
        return None
    req = CommonRequest()
    req.set_protocol_type("https")
    req.set_accept_format("json")
    req.set_method("POST")
    req.set_domain(billing["endpoint"])
    req.set_version("2017-12-14")
    req.set_action_name("DescribeInstanceBill")
    req.add_query_param("BillingCycle", dt.datetime.now().strftime("%Y-%m"))
    req.add_query_param("InstanceID", user["instance_id"])
    req.add_query_param("ProductCode", "ecs")
    req.add_query_param("PageNum", "1")
    req.add_query_param("PageSize", "300")
    data = json.loads(make_client(user, billing["region"]).do_action_with_exception(req).decode("utf-8"))
    if data.get("Success") is False:
        raise RuntimeError("%s: %s" % (data.get("Code") or "BSS", data.get("Message") or "failed"))
    body = data.get("Data") or {}
    items = body.get("Items") or []
    if isinstance(items, dict):
        items = items.get("Item") or []
    if isinstance(items, dict):
        items = [items]
    amount = sum(float(item.get("PretaxAmount", 0) or 0) for item in items
                 if isinstance(item, dict))
    currency = str(body.get("Currency") or "")
    if not currency:
        for item in items:
            if isinstance(item, dict) and item.get("Currency"):
                currency = str(item["Currency"])
                break
    return {
        "amount": round(amount, 6),
        "currency": currency or billing.get("currency_code") or "",
        "billing_cycle": dt.datetime.now().strftime("%Y-%m"),
        "checked_at": now_iso(),
        "checked_epoch": int(time.time()),
        "cached": False,
    }


def previous_bill(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    for account in state.get("accounts") or []:
        if account.get("name") == name and isinstance(account.get("billing"), dict):
            return account["billing"]
    return None


def collect(config: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    accounts = []
    running = stopped = errors = 0
    total_traffic = 0.0
    for user in config["users"]:
        row: dict[str, Any] = {
            "name": user["name"],
            "instance_id": user["instance_id"],
            "region": user["region"],
            "site": user["site"],
            "traffic_limit_gb": user["traffic_limit_gb"],
        }
        try:
            row["status"] = fetch_status(user)
            if row["status"] == "Running":
                running += 1
            else:
                stopped += 1
        except Exception as exc:
            errors += 1
            row["status"] = "Unknown"
            row["status_error"] = redact(exc, user)
        try:
            traffic = fetch_traffic_gb(user)
            row["traffic_gb"] = traffic
            total_traffic += traffic
            if user["traffic_limit_gb"]:
                row["traffic_percent"] = round(traffic / user["traffic_limit_gb"] * 100, 2)
        except Exception as exc:
            row["traffic_gb"] = None
            row["traffic_error"] = redact(exc, user)
        try:
            old = previous_bill(previous, user["name"])
            cache_ttl = config["billing_cache_seconds"]
            if not user["billing"].get("enabled"):
                row["billing"] = None
            elif (old and old.get("checked_epoch")
                    and time.time() - int(old["checked_epoch"]) < cache_ttl
                    and old.get("billing_cycle") == dt.datetime.now().strftime("%Y-%m")):
                row["billing"] = dict(old, cached=True)
            else:
                row["billing"] = fetch_bill(user)
        except Exception as exc:
            row["billing"] = None
            row["billing_error"] = redact(exc, user)
        accounts.append(row)
    return {
        "version": STATE_VERSION,
        "generated_at": now_iso(),
        "summary": {
            "accounts": len(accounts),
            "running": running,
            "stopped": stopped,
            "errors": errors,
            "traffic_gb": round(total_traffic, 3),
        },
        "accounts": accounts,
    }


def load_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(path: str, state: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def run_once(config: dict[str, Any], state_path: str) -> dict[str, Any]:
    state = collect(config, load_state(state_path))
    write_state(state_path, state)
    s = state["summary"]
    LOG.info("collected %s accounts: running=%s stopped=%s errors=%s traffic=%.3fGB",
             s["accounts"], s["running"], s["stopped"], s["errors"], s["traffic_gb"])
    return state


def handle_signal(signum, _frame):
    global STOP
    STOP = True
    LOG.info("signal %s received; stopping", signum)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="read-only Aliyun ECS/CDT fleet collector")
    ap.add_argument("--config", default="/data/config.json")
    ap.add_argument("--state", default="/data/fleet-state.json")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=int, default=0)
    ap.add_argument("--billing-cache-seconds", type=int, default=0)
    ap.add_argument("--log-level", default="INFO")
    args = ap.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
    except Exception as exc:
        LOG.error("config error: %s", exc)
        return 2
    if args.interval:
        config["interval_seconds"] = max(10, args.interval)
    if args.billing_cache_seconds:
        config["billing_cache_seconds"] = max(300, args.billing_cache_seconds)
    if args.once:
        try:
            run_once(config, args.state)
            return 0
        except Exception as exc:
            LOG.error("collector failed: %s", exc)
            return 1
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    LOG.info("starting read-only collector: %s accounts, interval=%ss",
             len(config["users"]), config["interval_seconds"])
    while not STOP:
        try:
            run_once(config, args.state)
        except Exception as exc:
            LOG.error("collector cycle failed: %s", exc)
        for _ in range(config["interval_seconds"]):
            if STOP:
                break
            time.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
