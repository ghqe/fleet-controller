#!/usr/bin/env python3
"""Read-only Aliyun ECS/CDT fleet collector.

Phase 1 of replacing aliyun-guard: poll instance status, account-level CDT
traffic, and per-instance bills, then write one atomic JSON state file. This
program never starts/stops instances and never writes the input config.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import random
import signal
import socket
import sys
import time
import urllib.error
import urllib.request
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
ALERT_THRESHOLDS = (80, 90, 95, 100)
# 2026-12-18：阿里云 API 偶发 timeout/429/connection reset 会让 error 状态来回翻转，
# 原逻辑每次 error 变化都推一条完整汇总，凌晨一次抖动就刷 6-7 条。改为：
#   · 连续 ERROR_CONFIRM_CYCLES 轮报错才推 error；同账号 ERROR_ALERT_COOLDOWN_SECONDS 冷却；
#   · 连续 RECOVERY_CONFIRM_CYCLES 轮恢复才推一条恢复；
#   · 报错轮不把 status/traffic 写成 Unknown/0，避免误判 status 变化。
ERROR_CONFIRM_CYCLES = 3
RECOVERY_CONFIRM_CYCLES = 2
ERROR_ALERT_COOLDOWN_SECONDS = 1800
# 2026-12-18：补齐 guard/开源项目都有的 API 重试与超时上限，避免读超时/429 直接
# 变成一轮 error（guard 用 3 次 1s/2s 退避；CDT-Monitor 用抖动指数退避 + 429/5xx 分类）。
ALIYUN_API_CONNECT_TIMEOUT_SECONDS = 5
ALIYUN_API_READ_TIMEOUT_SECONDS = 15
ALIYUN_REQUEST_ATTEMPTS = 3
ALIYUN_RETRY_BACKOFF_SECONDS = (1.0, 2.0)
DEFAULT_CONTROL = "/data/fleet-control.json"
DEFAULT_REPORT = "/opt/scripts/config.json"
DEFAULT_OUTBOX = "/data/fleet-outbox.json"
OUTBOX_MAX_SENT = 500
OUTBOX_BASE_BACKOFF_SECONDS = 30
OUTBOX_MAX_BACKOFF_SECONDS = 3600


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
    telegram = raw.get("telegram") if isinstance(raw.get("telegram"), dict) else {}
    notification_mode = str(raw.get("notification_mode") or "events").strip().lower()
    if notification_mode not in ("always", "events", "errors"):
        raise ConfigError("notification_mode must be always, events or errors")
    interval = int(raw.get("interval_seconds") or 60)
    cache = int(raw.get("billing_cache_seconds") or 3600)
    if interval < 10:
        raise ConfigError("interval_seconds must be >= 10")
    if cache < 300:
        raise ConfigError("billing_cache_seconds must be >= 300")
    return {
        "interval_seconds": interval,
        "billing_cache_seconds": cache,
        "notification_mode": notification_mode,
        "users": norm,
        "telegram": {
            "bot_token": str(telegram.get("bot_token") or ""),
            "chat_id": str(telegram.get("chat_id") or ""),
            "api_base_url": str(telegram.get("api_base_url") or "https://api.telegram.org").rstrip("/"),
            "enabled": bool(telegram.get("bot_token") and telegram.get("chat_id")),
        },
    }


def make_client(user: dict[str, Any], region: str | None = None) -> AcsClient:
    return AcsClient(
        user["ak"], user["sk"], region or user["region"],
        auto_retry=False,
        connect_timeout=ALIYUN_API_CONNECT_TIMEOUT_SECONDS,
        timeout=ALIYUN_API_READ_TIMEOUT_SECONDS,
    )


def redact(value: Any, user: dict[str, Any]) -> str:
    text = str(value)
    for secret in (user.get("ak"), user.get("sk")):
        if secret:
            text = text.replace(str(secret), "***")
    return text[:500]


def is_retryable_aliyun_error(exc: BaseException) -> bool:
    """Transient network / 429 / 5xx errors worth retrying on a fresh request."""
    pending = [exc]
    seen = set()
    markers = (
        "connection aborted", "connection reset", "connection reset by peer",
        "connection refused", "connection broken", "remote end closed connection",
        "unexpected_eof_while_reading", "ssleoferror", "read timed out",
        "connect timeout", "connection timed out", "timed out",
        "http status: 429", "throttl", "http status: 500", "http status: 502",
        "http status: 503", "http status: 504",
    )
    while pending:
        current = pending.pop(0)
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (ConnectionError, TimeoutError, socket.timeout)):
            return True
        status = None
        try:
            status = current.get_status()  # type: ignore[attr-defined]
        except Exception:
            pass
        if isinstance(status, int) and (status == 429 or 500 <= status < 600):
            return True
        text = str(current).lower()
        if any(marker in text for marker in markers):
            return True
        pending.extend(
            nested for nested in (
                getattr(current, "__cause__", None),
                getattr(current, "__context__", None),
            ) if isinstance(nested, BaseException)
        )
        pending.extend(
            nested for nested in getattr(current, "args", ())
            if isinstance(nested, BaseException)
        )
    return False


def _call_with_retry(user: dict[str, Any], label: str, func):
    for attempt in range(1, ALIYUN_REQUEST_ATTEMPTS + 1):
        try:
            return func()
        except Exception as exc:
            if attempt >= ALIYUN_REQUEST_ATTEMPTS or not is_retryable_aliyun_error(exc):
                raise
            base = ALIYUN_RETRY_BACKOFF_SECONDS[attempt - 1]
            delay = round(base + random.uniform(0, base * 0.5), 2)
            LOG.warning("[%s] transient API error, retry %d/%d in %.2fs: %s",
                        label, attempt + 1, ALIYUN_REQUEST_ATTEMPTS, delay,
                        redact(exc, user)[:240])
            time.sleep(delay)


def _sdk_json(user: dict[str, Any], label: str, region: str | None, build_request) -> dict[str, Any]:
    def once() -> dict[str, Any]:
        req = build_request()
        client = make_client(user, region)
        return json.loads(client.do_action_with_exception(req).decode("utf-8"))
    return _call_with_retry(user, label, once)


def fetch_instance(user: dict[str, Any]) -> dict[str, Any]:
    def build():
        req = DescribeInstancesRequest()
        req.set_protocol_type("https")
        req.set_accept_format("json")
        req.set_InstanceIds(json.dumps([user["instance_id"]]))
        return req
    data = _sdk_json(user, "ECS %s" % user["name"], None, build)
    instances = data.get("Instances", {}).get("Instance", [])
    if not instances:
        raise RuntimeError("instance not found")
    ins = instances[0]
    public_ip = ""
    for key in ("EipAddress", "PublicIpAddress"):
        obj = ins.get(key) or {}
        ips = obj.get("IpAddress") if isinstance(obj, dict) else None
        if isinstance(ips, list) and ips:
            public_ip = str(ips[0])
            break
        if isinstance(ips, str) and ips:
            public_ip = ips
            break
    return {
        "status": str(ins.get("Status") or "Unknown"),
        "public_ip": public_ip,
        "instance_type": str(ins.get("InstanceType") or ""),
    }


def fetch_traffic_gb(user: dict[str, Any]) -> float:
    def build():
        req = CommonRequest()
        req.set_protocol_type("https")
        req.set_accept_format("json")
        req.set_method("POST")
        req.set_domain("cdt.aliyuncs.com")
        req.set_version("2021-08-13")
        req.set_action_name("ListCdtInternetTraffic")
        return req
    data = _sdk_json(user, "CDT %s" % user["name"], "cn-hangzhou", build)
    details = data.get("TrafficDetails") or []
    total = sum(float(item.get("Traffic", 0) or 0) for item in details if isinstance(item, dict))
    return round(total / (1024.0 ** 3), 6)


def fetch_bill(user: dict[str, Any]) -> dict[str, Any] | None:
    billing = user["billing"]
    if not billing.get("enabled") or not billing.get("endpoint") or not billing.get("region"):
        return None

    def build():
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
        return req
    data = _sdk_json(user, "BILL %s" % user["name"], billing["region"], build)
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


def load_paused(path: str) -> dict[str, bool]:
    try:
        d = json.load(open(path, encoding="utf-8"))
        p = d.get("paused") if isinstance(d, dict) else None
        return {k: bool(v) for k, v in (p or {}).items()} if isinstance(p, dict) else {}
    except Exception:
        return {}


def load_thresholds(path: str) -> dict[str, dict[str, Any]]:
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for u in d.get("users") or []:
        iid = str(u.get("instance_id") or "")
        if not iid:
            continue
        out[iid] = {
            "threshold": float(u.get("bill_threshold") or 0.5),
            "symbol": str(u.get("currency") or "$"),
        }
    return out


def projected_bill(amount: float | None, now: dt.datetime | None = None) -> float | None:
    if amount is None:
        return None
    now = now or dt.datetime.now()
    days = (now.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    return amount / max(1, now.day) * days.day


def collect(config: dict[str, Any], previous: dict[str, Any],
            paused: dict[str, bool] | None = None,
            thresholds: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    accounts = []
    running = stopped = errors = 0
    total_traffic = 0.0
    prev_rows = {a.get("name"): a for a in (previous.get("accounts") or [])
                 if isinstance(a, dict) and a.get("name")}
    for user in config["users"]:
        row: dict[str, Any] = {
            "name": user["name"],
            "instance_id": user["instance_id"],
            "region": user["region"],
            "site": user["site"],
            "traffic_limit_gb": user["traffic_limit_gb"],
        }
        try:
            is_paused = bool((paused or {}).get(user["name"], False))
        except Exception:
            is_paused = False
        row["paused"] = is_paused
        prev_row = prev_rows.get(user["name"]) or {}
        try:
            inst = fetch_instance(user)
            row["status"] = inst["status"]
            row["public_ip"] = inst["public_ip"]
            row["instance_type"] = inst["instance_type"]
            if row["status"] == "Running":
                running += 1
            else:
                stopped += 1
        except Exception as exc:
            errors += 1
            row["status_error"] = redact(exc, user)
            if prev_row.get("status"):
                row["status"] = prev_row["status"]
                row["public_ip"] = prev_row.get("public_ip", "")
                row["instance_type"] = prev_row.get("instance_type", "")
                row["status_stale"] = True
            else:
                row["status"] = "Unknown"
            if row["status"] == "Running":
                running += 1
            else:
                stopped += 1
        paused_traffic = prev_row.get("traffic_gb") if is_paused else None
        if paused_traffic is not None:
            # 暂停（非当班）机器复用上一轮流量，减少 cdt.aliyuncs.com 调用与 429 压力。
            traffic = float(paused_traffic)
            row["traffic_gb"] = traffic
            row["traffic_cached"] = True
            total_traffic += traffic
            if user["traffic_limit_gb"]:
                row["traffic_percent"] = round(traffic / user["traffic_limit_gb"] * 100, 2)
        else:
            try:
                traffic = fetch_traffic_gb(user)
                row["traffic_gb"] = traffic
                total_traffic += traffic
                if user["traffic_limit_gb"]:
                    row["traffic_percent"] = round(traffic / user["traffic_limit_gb"] * 100, 2)
            except Exception as exc:
                row["traffic_error"] = redact(exc, user)
                if prev_row.get("traffic_gb") is not None:
                    traffic = float(prev_row["traffic_gb"])
                    row["traffic_gb"] = traffic
                    row["traffic_stale"] = True
                    total_traffic += traffic
                    if user["traffic_limit_gb"]:
                        row["traffic_percent"] = round(traffic / user["traffic_limit_gb"] * 100, 2)
                else:
                    row["traffic_gb"] = None
        try:
            old = previous_bill(previous, user["name"])
            cache_ttl = config["billing_cache_seconds"]
            if not user["billing"].get("enabled"):
                row["billing"] = None
            elif is_paused and isinstance(prev_row.get("billing"), dict):
                row["billing"] = dict(prev_row["billing"], cached=True)
            elif (old and old.get("checked_epoch")
                    and time.time() - int(old["checked_epoch"]) < cache_ttl
                    and old.get("billing_cycle") == dt.datetime.now().strftime("%Y-%m")):
                row["billing"] = dict(old, cached=True)
            else:
                row["billing"] = fetch_bill(user)
        except Exception as exc:
            row["billing_error"] = redact(exc, user)
            if isinstance(prev_row.get("billing"), dict):
                row["billing"] = dict(prev_row["billing"], cached=True, stale=True)
                row["billing_stale"] = True
            else:
                row["billing"] = None
        th = (thresholds or {}).get(user["instance_id"]) or {}
        b = row.get("billing") or {}
        row["bill_threshold"] = th.get("threshold", 0.5)
        row["bill_currency_symbol"] = th.get("symbol") or (
            "¥" if b.get("currency") == "CNY" else "$")
        row["bill_projected"] = projected_bill(b.get("amount"))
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


def load_alert_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_alert_state(path: str, state: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def send_telegram(config: dict[str, Any], text: str) -> bool:
    tg = config.get("telegram") or {}
    if not tg.get("enabled"):
        return False
    url = "%s/bot%s/sendMessage" % (tg["api_base_url"], tg["bot_token"])
    body = json.dumps({
        "chat_id": tg["chat_id"],
        "text": text,
        "disable_web_page_preview": True,
    }).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception as exc:
        msg = str(exc).replace(tg["bot_token"], "***")
        LOG.warning("telegram send failed: %s", msg[:300])
        return False


def alert_level(pct: float | None) -> int:
    if pct is None:
        return 0
    level = 0
    for t in ALERT_THRESHOLDS:
        if pct >= t:
            level = t
    return level


def load_outbox(path: str) -> dict[str, Any]:
    data = load_state(path)
    pending = data.get("pending") if isinstance(data.get("pending"), list) else []
    sent = data.get("sent") if isinstance(data.get("sent"), dict) else {}
    return {
        "version": 1,
        "pending": [p for p in pending if isinstance(p, dict) and p.get("id")],
        "sent": {str(k): v for k, v in sent.items()},
    }


def save_outbox(path: str, box: dict[str, Any]) -> None:
    write_state(path, box)


def enqueue_notification(path: str, event_id: str, text: str, now: int | None = None) -> bool:
    """Persist a notification once per stable event id (pending or recently sent)."""
    now = int(time.time()) if now is None else int(now)
    box = load_outbox(path)
    if event_id in box["sent"] or any(p.get("id") == event_id for p in box["pending"]):
        return False
    box["pending"].append({
        "id": event_id,
        "text": text,
        "created_at": now,
        "attempts": 0,
        "next_attempt_at": now,
        "last_error": "",
    })
    save_outbox(path, box)
    return True


def flush_outbox(config: dict[str, Any], path: str, now: int | None = None) -> dict[str, int]:
    """Deliver due outbox items with exponential backoff; persists across restarts."""
    if not (config.get("telegram") or {}).get("enabled"):
        return {"sent": 0, "failed": 0, "pending": len(load_outbox(path)["pending"])}
    now = int(time.time()) if now is None else int(now)
    box = load_outbox(path)
    pending, sent_count, failed = [], 0, 0
    for item in box["pending"]:
        if int(item.get("next_attempt_at") or 0) > now:
            pending.append(item)
            continue
        if send_telegram(config, str(item.get("text") or "")):
            sent_count += 1
            box["sent"][str(item["id"])] = now
            LOG.info("outbox sent id=%s", item["id"])
        else:
            failed += 1
            attempts = int(item.get("attempts") or 0) + 1
            base = min(OUTBOX_MAX_BACKOFF_SECONDS,
                       OUTBOX_BASE_BACKOFF_SECONDS * (2 ** (attempts - 1)))
            delay = int(round(base + random.uniform(0, base * 0.2)))
            item["attempts"] = attempts
            item["next_attempt_at"] = now + delay
            item["last_error"] = "telegram send failed"
            pending.append(item)
            LOG.warning("outbox send failed id=%s attempt=%d retry_in=%ss",
                        item["id"], attempts, delay)
    if len(box["sent"]) > OUTBOX_MAX_SENT:
        keep = sorted(box["sent"].items(), key=lambda kv: kv[1], reverse=True)[:OUTBOX_MAX_SENT]
        box["sent"] = dict(keep)
    box["pending"] = pending
    save_outbox(path, box)
    return {"sent": sent_count, "failed": failed, "pending": len(pending)}


def fmt_money(value: Any, symbol: str) -> str:
    if value is None:
        return "—"
    try:
        return "%s%.2f" % (symbol or "$", float(value))
    except (TypeError, ValueError):
        return "—"


def format_summary(current: dict[str, Any], elapsed: float,
                   events: list[tuple[str, str]]) -> str:
    s = current.get("summary") or {}
    accounts = current.get("accounts") or []
    warnings = sum(1 for kind, _ in events if kind == "traffic")
    errors = sum(1 for a in accounts
                 if a.get("status_error") or a.get("traffic_error") or a.get("billing_error"))
    lines = [
        "📊 [阿里云保活 - %s]" % dt.datetime.now().strftime("%m-%d %H:%M"),
        "📦 汇总: %s 实例 · 0 动作 · %s 警告 · %s 错误" %
        (s.get("accounts", len(accounts)), warnings, errors),
        "",
    ]
    for a in accounts:
        name = str(a.get("name") or "?")
        spec = str(a.get("spec") or "")
        lines.append("👤 " + name + ((" (" + spec + ")") if spec else ""))
        if a.get("paused"):
            lines.append("   📝 结果: 监控已暂停")
            lines.append("")
            continue
        status = str(a.get("status") or "Unknown")
        icon = "🟢 Running" if status == "Running" else "⚫ " + status
        lines.append("   🖥️ 状态: " + icon)
        lines.append("   📶 地址: " + (str(a.get("public_ip") or "—")))
        gb = a.get("traffic_gb")
        pct = a.get("traffic_percent")
        lines.append("   📉 流量: " + ("—" if gb is None else "%.2f GB%s" %
                     (float(gb), "" if pct is None else " (%.1f%%)" % float(pct))))
        bill = a.get("billing") or {}
        sym = str(a.get("bill_currency_symbol") or "$")
        lines.append("   🧾 账单: " + fmt_money(bill.get("amount"), sym))
        lines.append("   📈 预估: " + fmt_money(a.get("bill_projected"), sym))
        threshold = a.get("bill_threshold", 0.5)
        lines.append("   🚧 门槛: " + fmt_money(threshold, sym))
        projected = a.get("bill_projected")
        evaluate = "✅" if projected is None or float(projected) <= float(threshold) else "💸"
        lines.append("   📝 评价: " + evaluate)
        lines.append("   💳 余额: —")
        lines.append("")
    lines.append("⏱️ 耗时: %.1f 秒" % elapsed)
    return "\n".join(lines)


def maybe_alert(config: dict[str, Any], previous: dict[str, Any],
                current: dict[str, Any], alert_path: str, elapsed: float = 0.0,
                outbox_path: str | None = None) -> None:
    """Send only confirmed transitions/threshold crossings; first run seeds silently."""
    if not (config.get("telegram") or {}).get("enabled"):
        return
    alerts = load_alert_state(alert_path)
    initialized = bool(alerts.get("initialized"))
    old_status = alerts.get("status") if isinstance(alerts.get("status"), dict) else {}
    old_level = alerts.get("traffic_level") if isinstance(alerts.get("traffic_level"), dict) else {}
    old_err_streak = alerts.get("error_streak") if isinstance(alerts.get("error_streak"), dict) else {}
    old_ok_streak = alerts.get("ok_streak") if isinstance(alerts.get("ok_streak"), dict) else {}
    old_alerted = alerts.get("error_alerted") if isinstance(alerts.get("error_alerted"), dict) else {}
    old_alert_at = alerts.get("error_alert_at") if isinstance(alerts.get("error_alert_at"), dict) else {}
    month = dt.datetime.now().strftime("%Y-%m")
    if alerts.get("month") != month:
        old_level = {}
    now_epoch = int(time.time())
    new_status, new_level, new_error = {}, {}, {}
    new_err_streak, new_ok_streak, new_alerted, new_alert_at = {}, {}, {}, {}
    events: list[tuple[str, str]] = []
    for a in current.get("accounts") or []:
        name = a.get("name")
        if not name:
            continue
        # 监控已暂停（非当班）的机器不参与告警：它们停机/被临时拉起时正文只显示
        # “监控已暂停”，状态变化却仍会触发推送，看起来像重复误报（2026-12-12）。
        if a.get("paused"):
            continue
        status_err = bool(a.get("status_error"))
        traffic_err = bool(a.get("traffic_error"))
        billing_err = bool(a.get("billing_error"))
        has_error = bool(status_err or traffic_err or billing_err)
        new_error[name] = has_error

        # 报错轮保留上次有效 state，不把 Unknown / 0 当作真实状态变化。
        if status_err or not a.get("status"):
            status = old_status.get(name)
        else:
            status = str(a.get("status"))
        if status is not None:
            new_status[name] = status
        pct = None if traffic_err else a.get("traffic_percent")
        if pct is None:
            lvl = int(old_level.get(name) or 0)
        else:
            lvl = alert_level(pct)
        new_level[name] = lvl

        err_streak = int(old_err_streak.get(name) or 0)
        ok_streak = int(old_ok_streak.get(name) or 0)
        alerted = bool(old_alerted.get(name, False))
        last_alert_at = int(old_alert_at.get(name) or 0)
        if has_error:
            err_streak += 1
            ok_streak = 0
            if (not alerted and err_streak >= ERROR_CONFIRM_CYCLES
                    and now_epoch - last_alert_at >= ERROR_ALERT_COOLDOWN_SECONDS):
                if initialized:
                    events.append(("error", name))
                alerted = True
                last_alert_at = now_epoch
        else:
            ok_streak += 1
            err_streak = 0
            if alerted and ok_streak >= RECOVERY_CONFIRM_CYCLES:
                if initialized:
                    events.append(("recovery", name))
                alerted = False
        new_err_streak[name] = err_streak
        new_ok_streak[name] = ok_streak
        new_alerted[name] = alerted
        new_alert_at[name] = last_alert_at

        if not initialized:
            continue
        if status is not None and old_status.get(name) not in (None, status):
            events.append(("status", name))
        if pct is not None and lvl > int(old_level.get(name) or 0):
            events.append(("traffic", name))
    if initialized:
        mode = config.get("notification_mode") or "events"
        if mode == "always":
            should_send = True
        elif mode == "errors":
            should_send = any(kind == "error" for kind, _ in events)
        else:
            should_send = bool(events)
        if should_send:
            text = format_summary(current, elapsed, events)
            if outbox_path:
                sig = "|".join("%s:%s" % (kind, name) for kind, name in events)
                event_id = hashlib.sha256((sig + "\n" + text).encode("utf-8")).hexdigest()[:24]
                if not enqueue_notification(outbox_path, event_id, text):
                    LOG.info("outbox duplicate suppressed id=%s", event_id)
            else:
                send_telegram(config, text)
    write_alert_state(alert_path, {
        "initialized": True,
        "month": month,
        "status": new_status,
        "traffic_level": new_level,
        "error": new_error,
        "error_streak": new_err_streak,
        "ok_streak": new_ok_streak,
        "error_alerted": new_alerted,
        "error_alert_at": new_alert_at,
        "updated_at": now_iso(),
    })
    if not initialized:
        LOG.info("alert state seeded silently; no startup notifications")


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


def run_once(config: dict[str, Any], state_path: str, alert_path: str,
             control_path: str = DEFAULT_CONTROL,
             report_path: str = DEFAULT_REPORT,
             outbox_path: str = DEFAULT_OUTBOX) -> dict[str, Any]:
    started = time.time()
    previous = load_state(state_path)
    state = collect(config, previous, load_paused(control_path), load_thresholds(report_path))
    maybe_alert(config, previous, state, alert_path, time.time() - started, outbox_path)
    write_state(state_path, state)
    flush_outbox(config, outbox_path)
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
    ap.add_argument("--alert-state", default="/data/fleet-alert-state.json")
    ap.add_argument("--control", default=DEFAULT_CONTROL)
    ap.add_argument("--report-config", default=DEFAULT_REPORT)
    ap.add_argument("--outbox", default=DEFAULT_OUTBOX)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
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
    if args.test_telegram:
        state = load_state(args.state)
        if not state:
            state = collect(config, {}, load_paused(args.control), load_thresholds(args.report_config))
        ok = send_telegram(config, format_summary(state, 0.0, []))
        print("telegram test:", "ok" if ok else "failed")
        return 0 if ok else 1
    if args.once:
        try:
            run_once(config, args.state, args.alert_state, args.control, args.report_config, args.outbox)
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
            run_once(config, args.state, args.alert_state, args.control, args.report_config, args.outbox)
        except Exception as exc:
            LOG.error("collector cycle failed: %s", exc)
        for _ in range(config["interval_seconds"]):
            if STOP:
                break
            time.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
