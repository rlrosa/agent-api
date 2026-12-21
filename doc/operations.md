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
  no readable, non-empty token file is in `~/.gemini/antigravity-cli/`. Either file name
  counts (`antigravity-oauth-token-unified`, or agy 1.3.5's `antigravity-oauth-token`), so a stale
  file of the old name can read as OK after the new one is gone.
- A check that cannot run (CLI missing, a timeout, output it cannot parse) is an alert too.

It prints one `OK <agent>: ...` or `ALERT <agent>: ...` line per agent (or one JSON object with
`--json`) and exits `0` when all are OK, `1` when any needs action, `2` on a usage error. It never
prints a token, e-mail address or org id. An `ALERT` line names the expiry time, not the time
left, so its text does not change between runs until the situation does: a watchdog that
deduplicates on the text sends each alert once. With `--json`, deduplicate on
`(agent, status, detail)` of each entry in `agents`, never on the whole object: `checked_at` and
`seconds_remaining` change every run. It sends no notification itself. The host watchdog
runs it on its 15-minute timer, as the user that runs `agent-api.service`, and sends the `ALERT`
lines through its own Telegram path:

```bash
/home/ubuntu/agent-api/scripts/check-auth-expiry          # human-readable
/home/ubuntu/agent-api/scripts/check-auth-expiry --json   # for the watchdog
```

`claude` is looked up on `PATH`, then in `~/.local/bin/claude` (a systemd user timer usually has
no `~/.local/bin` on `PATH`); `--claude-bin` overrides both.

What an alert asks for:

- `expired` or `expiring_soon`: run `claude auth login` (claude) or `SSH_CONNECTION=1 agy` (agy)
  on the host.
- `unknown`: the check itself could not run (CLI missing, a timeout, unreadable output). Look at
  the detail text before logging in again.

Only `claude` is run, and only as `claude auth status --json`. It gets the environment jobs get
(`PATH`, `HOME` and `SSH_CONNECTION=1`, no D-Bus; see `build_scrubbed_env()` and the keyring trap in
`AGENTS.md`), so a token variable in the watchdog's own environment cannot hide the expiry of the
login jobs use. The agy check never runs agy: it reads one byte of the token file.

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
