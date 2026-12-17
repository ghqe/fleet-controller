# fleet-controller

A small, **read-only** Aliyun ECS / CDT fleet collector.

This is a Phase 1 component for replacing the monitoring side of
[`aliyun-guard`](https://github.com/Felix666-ship-it/aliyun-guard) without
copying the whole guard program.

A source snapshot of the production Infra Mesh console UI (Tabler + Apple
theme) is in [`console/`](console/README.md). It is frontend-only and requires
the infra-mesh `stack-console.py` API to run.

It only:

- queries ECS instance status;
- queries account-level CDT traffic;
- queries per-instance `DescribeInstanceBill` (cached by default for 1 hour);
- writes an atomic JSON state file.

It **never** starts/stops instances, never edits the input config, and never
prints AK/SK.

It can send Telegram alerts on status transitions, traffic threshold crossings
(80/90/95/100%) and confirmed collector errors. Notifications use a full
fleet-summary format (status, public IP, traffic, bill, projection, threshold,
evaluation) and the first run only seeds alert state silently. Transient API
errors are debounced: an error alert requires 3 consecutive failing cycles
(with a 30-minute per-account cooldown) and recovery requires 2 consecutive
clean cycles; error cycles keep the last valid status/traffic instead of
flipping to Unknown/0. Aliyun SDK calls disable implicit retries, use bounded
connect/read timeouts, and retry up to 3 times with 1s/2s + jitter backoff on
network errors, HTTP 429 and 5xx. Paused (off-shift) accounts reuse their
previous traffic/billing values and skip the CDT/billing API calls. Error
cycles preserve the previous valid status/traffic/billing in state with
`*_stale`/`*_error` markers. `notification_mode` supports `always` / `events`
(default) / `errors` (only confirmed error notifications). Notifications go
through a persistent outbox (`/data/fleet-outbox.json`, 600): each notification
has a stable event id for deduplication, send failures stay queued and retry
with exponential backoff (`30s` doubling up to `3600s`), and pending items are
flushed on every collector cycle and survive restarts.

## Why

The existing guard does much more than the fleet needs today. This collector
provides the read-only data plane first, so a controller/UI can move off
guard's log/state files gradually.

## Install

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

On the current tds-eu host, the existing guard venv already has the SDK:

```bash
/opt/aliyun-guard/venv/bin/python fleet_controller.py --once \
  --config /data/config.json --state /data/fleet-state.json
```

## Config

The collector reads the same user shape as guard, but only consumes the fields
it needs. Copy `config.example.json` and fill in credentials locally; never
commit it.

```json
{
  "interval_seconds": 60,
  "billing_cache_seconds": 3600,
  "users": [
    {
      "name": "HK-CDT1",
      "ak": "<access-key>",
      "sk": "<secret-key>",
      "region": "cn-hongkong",
      "instance_id": "i-xxxx",
      "traffic_limit_gb": 188,
      "site": "HK",
      "billing": {
        "enabled": true,
        "endpoint": "business.aliyuncs.com",
        "region": "cn-hangzhou",
        "currency_code": "USD",
        "currency_symbol": "$"
      }
    }
  ]
}
```

`config.json` and `fleet-state.json` are mode 600; `.gitignore` excludes them.

## Run

```bash
# one snapshot
python3 fleet_controller.py --once

# long-running service (systemd uses this)
python3 fleet_controller.py \
  --config /data/config.json \
  --state /data/fleet-state.json
```

Bill thresholds can be supplied by a report-config file (`--report-config`,
default `/opt/scripts/config.json`); missing thresholds default to 0.5. Paused
state is read from `--control` (default `/data/fleet-control.json`).

Alert state is kept in `/data/fleet-alert-state.json` (600). Test the channel
without waiting for a transition:

```bash
python3 fleet_controller.py --config /data/config.json --test-telegram
```

State shape:

```json
{
  "version": 1,
  "generated_at": "2026-12-12T18:00:00+08:00",
  "summary": {
    "accounts": 5,
    "running": 2,
    "stopped": 3,
    "errors": 0,
    "traffic_gb": 12.34
  },
  "accounts": [
    {
      "name": "HK-CDT1",
      "status": "Stopped",
      "traffic_gb": 3.2,
      "traffic_percent": 1.7,
      "billing": {
        "amount": 0.13,
        "currency": "USD",
        "billing_cycle": "2026-12",
        "checked_at": "2026-12-12T18:00:00+08:00",
        "cached": false
      }
    }
  ]
}
```

## systemd

See `systemd/fleet-controller.service`. Adjust paths if not using
`/opt/fleet-controller` and `/data`.

```bash
install -m 755 fleet_controller.py /opt/fleet-controller/
install -m 644 systemd/fleet-controller.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now fleet-controller
systemctl status fleet-controller
```

## Safety

- Read-only by construction: no ECS Start/Stop calls in this code.
- Credentials are read only from the config and are never logged.
- Errors are redacted before being written to state.
- Billing is cached to avoid hammering BSS every polling cycle.

## License

MIT. See `LICENSE`.
