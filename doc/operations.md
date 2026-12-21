# Operational Guide & Service Management

## Service Architecture
`agent-api` runs as a systemd user unit on `0.0.0.0:8090`.

- **Main Unit**: `agent-api.service` (`/home/ubuntu/.config/systemd/user/agent-api.service`)
- **Environment File**: `~/.config/agent-api/env` (permissions `0600`)
- **Database**: SQLite WAL mode (`./data/jobs.db` and `./data/events.db`)

## Service Commands

```bash
# Check service status
systemctl --user status agent-api.service --no-pager

# Restart service
systemctl --user restart agent-api.service

# View live logs
journalctl --user -u agent-api.service -f

# Check health endpoint
curl -s http://127.0.0.1:8090/healthz | jq .
```

## Security & Auth Alerting Watchdog

A dedicated watchdog timer checks authentication failure metrics every 15 minutes:

```bash
# Check timer status
systemctl --user status agent-api-auth-check.timer --no-pager

# Check watchdog script manually
/home/ubuntu/agent/check_agent_api_auth.py

# View watchdog logs
journalctl --user -u agent-api-auth-check.service --no-pager
```

### Login expiry check

`scripts/check-auth-expiry` warns before a host login that jobs depend on runs out, so the
operator can log in again by hand before jobs start failing:

- **claude**: reads `loginExpiresAt` from `claude auth status --json`. It alerts when the login
  has expired, when no one is logged in, or when less than 72 hours are left (`--warn-hours`).
- **agy**: keeps a refresh token on disk and reports no expiry date. The check alerts only when
  no readable, non-empty token file is in `~/.gemini/antigravity-cli/`.
- A check that cannot run (CLI missing, a timeout, output it cannot parse) is an alert too.

It prints one `OK <agent>: ...` or `ALERT <agent>: ...` line per agent (or one JSON object with
`--json`) and exits `0` when all are OK, `1` when any needs action, `2` on a usage error. It never
prints a token, e-mail address or org id. It sends no notification itself: the host watchdog runs
it on its 15-minute timer, as the user that runs `agent-api.service`, and sends the `ALERT` lines
through its own Telegram path with its usual deduplication:

```bash
/home/ubuntu/agent-api/scripts/check-auth-expiry          # human-readable
/home/ubuntu/agent-api/scripts/check-auth-expiry --json   # for the watchdog
```

When it alerts: run `claude auth login` (claude) or `SSH_CONNECTION=1 agy` (agy) on the host.
The CLIs run with `DBUS_SESSION_BUS_ADDRESS` removed and `SSH_CONNECTION=1` set, for the
keyring reason in `AGENTS.md`.

## Model Fallback Alerting

When an agent CLI stops recognising a model, jobs can retry once if a sibling model is available. Agy has no
same-provider sibling fallback for `gpt-oss-120b`, and a sibling retry may also fail. Check failed jobs during
an outage. Alert on a non-empty `model_fallbacks` in
`curl -s http://127.0.0.1:8090/healthz | jq .model_fallbacks`, or on the `MODEL_FALLBACK` WARNING log line.
`direction: "up"` means the retry used a pricier model. Counters reset on service restart.

## Troubleshooting & Log Inspection
- **Events Log Endpoint**: `GET /v1/logs?level=ERROR&limit=50`
- **Security Endpoint**: `GET /v1/stats/security`
- **Dashboard UI**: `http://192.168.87.132:8090/dashboard` or `https://agent-api.rela.uy/dashboard`
