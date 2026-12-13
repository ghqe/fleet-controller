# Console UI snapshot

This directory is a **source snapshot** of the Infra Mesh console UI, copied from
the production repository:

- `ghqe/infra-mesh` — `scripts/console2.html`, `scripts/cdt-page.html`,
  `scripts/assets/tabler/`

Snapshot date: **2026-12-13** (infra-mesh `4944fb6`, `console2.html` refreshed).

## What is here

| Path | Purpose |
|---|---|
| `console2.html` | Main console: fleet, shift, nodes, rules, system, CDT edit/add |
| `cdt-page.html` | `/cdt` detail page: shift history, trends, certs, per-machine details |
| `assets/tabler/` | Vendored Tabler 1.8.2 (MIT) + Apple theme override |
| `icon.svg`, `icon-180.png`, `icon-512.png`, `manifest.webmanifest` | UI icons/PWA manifest |

## Not a standalone app

These pages are the frontend only. Production is served by
**`infra-mesh/scripts/stack-console.py`** (Python stdlib HTTP server) with:

- session login/TOTP and CSRF;
- `GET /api/status`, `GET /api/cdt`, `GET /api/cdt/detail`;
- write APIs for rules, shift, CDT add/edit, cert sync, probes, publish, tsnet;
- `/data/config.json`, `/data/fleet-state.json`, `/data/fleet-control.json`,
  `/data/cdt-shift.json` and the infra-mesh helper scripts.

Opening these files from a plain static server will render the shell, but the
API calls will 404; the production login and data plane are not included.
`./classic` and `/cdt` links also only resolve behind `stack-console.py`.

## Source of truth

Do not edit these files here for production. Make changes in `infra-mesh`, test
against `stack-console.py`, then refresh this snapshot:

```bash
cp infra-mesh/scripts/console2.html      fleet-controller/console/console2.html
cp infra-mesh/scripts/cdt-page.html      fleet-controller/console/cdt-page.html
cp -a infra-mesh/scripts/assets/tabler/. fleet-controller/console/assets/tabler/
```

The Tabler files are MIT; see `assets/tabler/LICENSE`.

## Security notes

- No AK/SK, tokens, session secrets or `.env` content are included.
- Public IPs are masked in the UI by default (`47.243.***.***`); the masking is
  display-only, not a security boundary.
