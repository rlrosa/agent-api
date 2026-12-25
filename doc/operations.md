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
  A login ends somewhere in a 3-day range and `loginExpiresAt` is the end of that range
  ([Claude Code docs](https://code.claude.com/docs/en/authentication)), so the time left is counted
  to its start: the alert comes 6 days before `loginExpiresAt`. With `--json`, `earliest_end_at` is the
  start of the range; `expires_at` and `seconds_remaining` are about its end.
- **claude with a [long-lived token](#claude-long-lived-token)**: when the service's env file
  (`~/.config/agent-api/env`) sets `CLAUDE_CODE_OAUTH_TOKEN`, jobs do not use the
  login, so its expiry is ignored. The CLI reports no expiry for a token: the check uses the date in
  `CLAUDE_TOKEN_EXPIRES`, and alerts when none is recorded. It also alerts when claude would pick
  another credential than the token. It cannot tell that a token was revoked or
  mistyped: `claude auth status` does not test it. It reads the file, not the running service, so
  restart the service right after editing the file.
- **claude's host login next to a token**: with `--host-login` the check ignores the service's token and
  looks at the login on the host. Interactive sessions there use that login, not the token.
- **another service's token**: `--env-file <path>` checks the token in that service's env file, with its
  own `CLAUDE_TOKEN_EXPIRES`. The alert names that path. A file without a token is an alert: the check
  never falls back to the host login there. Leave the option out for agent-api's own file: which variables
  reach its jobs depends on `PASSTHROUGH_ENV`, and only the default run applies that.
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
  on the host. When the text names `CLAUDE_CODE_OAUTH_TOKEN`, [renew the token](#renew) instead.
- `unknown`: the check itself could not run (CLI missing, a timeout, unreadable output). Look at
  the detail text before logging in again.

Only `claude` is run, and only as `claude auth status --json`. It gets the environment jobs get
(`PATH`, `HOME` and `SSH_CONNECTION=1`, no D-Bus; see `build_scrubbed_env()` and the keyring trap in
`AGENTS.md`), plus the token when the service's env file has one, so a token variable in the watchdog's
own environment cannot hide the expiry of the login jobs use. The agy check never runs agy: it reads one byte of the token file.

## Claude long-lived token

By default `claude` jobs use the host's `claude` login, which ends after some weeks and has to be renewed
by hand. With `CLAUDE_CODE_OAUTH_TOKEN` set in the service's env file, `claude` jobs and sessions use that
one-year token (from `claude setup-token`) instead:

- Only `claude` gets it. `agy` never does, even if `PASSTHROUGH_ENV` names it.
- The host login (`~/.claude/.credentials.json`) is no longer mounted into the claude sandbox.
- It is masked as `[REDACTED]` if an agent prints it, and is never logged, stored or put on a command line.
- Unset or empty means the host login, as before.

**Which credential claude uses**
([Claude Code docs](https://code.claude.com/docs/en/authentication#authentication-precedence)), first match
wins: cloud provider settings, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, `apiKeyHelper`,
`CLAUDE_CODE_OAUTH_TOKEN`, then the stored login. So do not list the first ones in `PASSTHROUGH_ENV` or set them
in the host's `~/.claude/settings.json`. A revoked or expired token makes jobs fail: claude
[does not fall back](https://code.claude.com/docs/en/errors#oauth-token-revoked-or-expired) to the stored
login. Do not add `--bare` to `AGENT_FLAGS_CLAUDE`: it ignores the token.

The token is a secret and stays on the server. Never put it in a ticket, a chat, a commit or a command line.

### Restarts and running jobs

A restart, by hand or by the automatic deploy, stops the agents that are running:

- A **running job** ends as `failed` (`Process exited with exit code -15`) and is **not** retried.
- **Queued jobs** are kept and run after the restart.
- **Sessions** are closed. A turn in progress fails, and the caller has to open a new session.

Before a restart by hand, wait until both counts are `0` (`active_sessions` includes idle sessions, which a
restart closes too):

```bash
curl -s http://127.0.0.1:8090/healthz | jq '{running_count, active_sessions}'
```

### Turn it on

Run as the user that runs `agent-api.service`, after the deploy that contains this feature.

1. Add the token and the day it ends (one year after it was created) to the env file. `read -s` keeps the
   token off the screen, the shell history and the process list:

   ```bash
   cd ~/.config/agent-api
   chmod 600 env
   read -rsp 'Token: ' T; echo
   read -rp 'Day it ends (YYYY-MM-DD): ' D
   printf '\nCLAUDE_CODE_OAUTH_TOKEN=%s\nCLAUDE_TOKEN_EXPIRES=%s\n' "$T" "$D" >> env
   unset T D
   stat -c '%a %U' env    # must print 600 and the service's user
   ```

2. Check that nothing is running (above), then restart and check that the service has the variable. This
   prints a count, never the value:

   ```bash
   systemctl --user restart agent-api.service
   P=$(systemctl --user show -p MainPID --value agent-api.service)
   tr '\0' '\n' < /proc/$P/environ | grep -c '^CLAUDE_CODE_OAUTH_TOKEN=.'    # must print 1
   ```

3. Test `claude`. This is the only real test of the token. On a bad token the job is `failed` and `stdout`
   holds the API error:

   ```bash
   curl -s http://127.0.0.1:8090/v1/jobs -H 'Content-Type: application/json' \
     -d '{"agent":"claude","prompt":"Reply with the word ok","wait":60}' | jq '{status, stdout, error}'
   ```

4. Test `agy`, and check while it runs that its process does not have the token:

   ```bash
   curl -s http://127.0.0.1:8090/v1/jobs -H 'Content-Type: application/json' \
     -d '{"agent":"agy","prompt":"Write 300 words about the sea","wait":60}' | jq '{status, error}' &
   sleep 3
   for p in $(pgrep -x agy); do tr '\0' '\n' < /proc/$p/environ | grep -c '^CLAUDE_CODE_OAUTH_TOKEN='; done
   wait    # every count must be 0; with no count at all the job was too fast, run it again
   ```

5. Run `scripts/check-auth-expiry`. The `claude` line must name `CLAUDE_CODE_OAUTH_TOKEN` and the date.

### Roll back

Remove both lines and restart (after checking that nothing is running):

```bash
sed -i '/^CLAUDE_CODE_OAUTH_TOKEN=/d; /^CLAUDE_TOKEN_EXPIRES=/d' ~/.config/agent-api/env
systemctl --user restart agent-api.service
/home/ubuntu/agent-api/scripts/check-auth-expiry --agents claude
```

Jobs then use the host login again, so it must still be valid. If the check says it has expired, run
`claude auth login` on the host. No code change is needed.

### Renew

The token cannot be extended, only replaced. When the check warns (72 hours before `CLAUDE_TOKEN_EXPIRES`):

1. Run `claude setup-token` in a wide terminal and approve it in the browser. It prints the new token once
   and saves it nowhere.
2. Remove the two old lines with the `sed` command above, then follow [Turn it on](#turn-it-on).
3. Once the claude test passes, log out only the old token in claude.ai: Settings > Account, "Where you're
   logged in", or Settings > Claude Code
   ([help page](https://support.claude.com/en/articles/10310342-how-do-i-log-out-of-all-active-sessions)). Do
   not use "Log out of all devices": it also ends the new token and the host login. If a token may have
   leaked, log it out at once, before replacing it.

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
