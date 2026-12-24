# Agent API Service

A lightweight, secure FastAPI HTTP service that exposes CLI-based AI agents (`agy` and `claude`) as non-interactive backend jobs for document and image processing tasks, and warm conversational sessions for interactive messaging bots.

## Architecture Overview

`agent-api` provides dual execution surfaces: one-shot queue jobs (`/v1/jobs`) for batch OCR and document tasks, and warm conversational sessions (`/v1/sessions`) for interactive WhatsApp/chat bots with stdio prompt cache reuse.

```mermaid
flowchart LR
    Ingress["Client Ingress (Cloudflare Tunnel / Trusted LAN)"] --> Auth["Auth Boundary & Rate Limiter"]
    Auth --> Surface{"API Surface"}
    Surface -->|"One-Shot (/v1/jobs)"| Jobs["Job Queue & Dispatcher"]
    Jobs --> BwrapJobs["bwrap Sandbox (Fresh per job)"]
    Surface -->|"Multi-Turn (/v1/sessions)"| Sessions["Warm Session Pool (SessionManager)"]
    Sessions --> BwrapSessions["bwrap Sandbox (Warm stdin stream)"]
```

## Security & Sandbox Confinement
- **Fail-Closed Sandbox**: Jobs execute inside isolated `bubblewrap` (`bwrap`) mounts. If confinement is missing or unexecutable, jobs fail closed by default (`ALLOW_UNCONFINED=0`).
- **SSRF Redirect Guard**: Every HTTP redirect hop is validated against restricted loopback, private, and metadata IP ranges.
- **Named API Keys**: Supports multiple named keys (`API_KEYS=name1:key1,name2:key2`) with constant-time verification (`secrets.compare_digest`). Key names are logged; secret values are never logged.
- **Sliding-Window Rate Limit & Queue Cap**: Throttles per-caller requests (`RATE_LIMIT_PER_MIN=60`) and caps pending jobs (`MAX_PENDING_JOBS=100`).
- **Observability Dashboard**: Single-page monitoring dashboard at `http://192.168.87.132:8090/dashboard` or `https://agent-api.rela.uy/dashboard`.

### Detailed Documentation Links
- [Multi-Turn Sessions Guide](doc/sessions.md) — Warm conversational sessions, stream-json adapters, FIFO queuing, and 15m idle auto-close.
- [Security Architecture](doc/security.md) — Threat model, fail-closed sandbox, SSRF protections, and residual risks.
- [Operations & Monitoring](doc/operations.md) — Service management, logs, and auth-failure watchdog timer.
- [Networking & IP Whitelisting](doc/networking.md) — Network paths and step-by-step IP whitelisting guide.

---

## Getting Started from Scratch

### Automated Installation (Recommended)
Run the idempotent installer script to verify dependencies, create `.venv`, generate an initial API key at `~/.config/agent-api/env` (mode `0600`), and set up the systemd user service:

```bash
./scripts/install.sh
```

### Manual Step-by-Step Setup

#### 1. System Prerequisites
Ensure system packages are installed. Note that Debian/Ubuntu systems do not provide a global system `pip`; use `python3-venv` to create a virtual environment and use `.venv/bin/pip`.

```bash
# Install system packages (Ubuntu/Debian)
sudo apt-get update && sudo apt-get install -y bubblewrap python3-venv sqlite3
```

#### 2. Virtual Environment & Dependencies
```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

#### 3. Configuration & Security Key Setup
Create `~/.config/agent-api/env` with mode `0600` (using an unquoted `EOF` heredoc so `${HOME}` expands to an absolute path, as systemd `EnvironmentFile=` does not expand `${HOME}` at runtime):

```bash
mkdir -p ~/.config/agent-api
cat << EOF > ~/.config/agent-api/env
PATH="${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
SSH_CONNECTION="1"
API_KEY="YOUR_GENERATED_SECURE_API_KEY"
HOST="0.0.0.0"
PORT="8090"
TRUSTED_NETWORKS="127.0.0.1/32,::1/128,127.0.0.0/8"
MAX_CONCURRENCY="3"
JOB_TIMEOUT="120"
LOG_LEVEL="INFO"
EOF
chmod 0600 ~/.config/agent-api/env
```

#### 3b. `agy` CLI Authentication & Desktop Keyring Trap
Inside `bwrap`, `~/.gemini` is mounted read-only (`--ro-bind`) and `/run/user/<uid>/bus` is not mounted. `agy` therefore reads `~/.gemini/antigravity-cli/antigravity-oauth-token` and uses its long-lived `refresh_token` to refresh expired access tokens in memory on every job run (even though saving the refreshed access token back to the read-only mount logs a harmless warning).

> [!CAUTION]
> **Desktop Hosts Running `gnome-keyring-daemon`**:
> On non-headless machines where `gnome-keyring-daemon` (`org.freedesktop.secrets`) is listening on `/run/user/<uid>/bus`, running `agy` **outside** `bwrap` without `SSH_CONNECTION` set causes `agy` (`composite_token_storage.go`) to switch to OS Keyring mode and **migrate/delete** `~/.gemini/antigravity-cli/antigravity-oauth-token` from disk, breaking all subsequent `bwrap`-confined jobs with `Authentication required`.
>
> - Always authenticate `agy` in file-storage mode:
>   ```bash
>   SSH_CONNECTION=1 agy login
>   ```
> - If running `agy` interactively from a local desktop terminal (non-SSH) on the server host, export `SSH_CONNECTION=1` in your shell profile (`~/.bashrc`) so local invocations never migrate the file token into `gnome-keyring-daemon`.
> - Within `agent-api`, `build_scrubbed_env()` strips `DBUS_SESSION_BUS_ADDRESS` and injects `SSH_CONNECTION="1"` for both job subprocesses (`app/runner.py`) and `/usage` quota checks (`app/agy_quota.py`).

#### 4. Persistent Service Management (`systemd --user` & Linger)
Install the systemd user unit and enable user process lingering so `agent-api` survives logouts and system reboots:

```bash
mkdir -p ~/.config/systemd/user
cat << 'EOF' > ~/.config/systemd/user/agent-api.service
[Unit]
Description=Agent API Job Queue Service
After=network.target

[Service]
Type=simple
WorkingDirectory=/home/ubuntu/agent-api
EnvironmentFile=%h/.config/agent-api/env
ExecStart=/home/ubuntu/agent-api/.venv/bin/uvicorn app.main:app --host ${HOST} --port ${PORT}
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

# Enable linger for current user
loginctl enable-linger $(whoami)

# Reload daemon and start service
systemctl --user daemon-reload
systemctl --user enable agent-api.service
systemctl --user restart agent-api.service
```

#### 5. Verify Installation
```bash
curl -s http://127.0.0.1:8090/healthz | jq .
```

Expected output:
```json
{
  "status": "ok",
  "version": "0.1.0",
  "confinement": {
    "enabled": true,
    "available": true,
    "mode": "enforced"
  }
}
```

---

## Quick Reference & Commands


### 3. Setting Up Authentication on Client Machines

To authenticate API requests from a remote client machine or local terminal, set the `AGENT_API_KEY` environment variable:

1. **On the Server Host**: Inspect your secret key:
   ```bash
   cat ~/.config/agent-api/env
   # Or load directly into shell on the server host:
   # export AGENT_API_KEY=$(grep -oP 'API_KEY=\K.*' ~/.config/agent-api/env | tr -d '"')
   ```

2. **On the Client Machine**: Export your key into your client shell:
   ```bash
   export AGENT_API_KEY="your-copied-api-key"
   ```

> [!IMPORTANT]
> Do **not** run `grep ~/.config/agent-api/env` on a remote client machine, as that file exists only on the server host. Running inline subshells on a client expands to empty (`-H "X-API-Key: "`), which strips the header and causes HTTP 401 Unauthorized errors.

### 4. Monitoring & Logs

The service is monitored by the Server Watchdog (`~/agent`) which tracks service status (`user:agent-api.service`) and verifies `http://localhost:8090/healthz`.

- **Check Service Status**:
  ```bash
  systemctl --user status agent-api
  ```
- **Follow Live Streamed Logs**:
  ```bash
  journalctl --user -u agent-api -f
  ```
- **View Recent 100 Log Lines**:
  ```bash
  journalctl --user -u agent-api -n 100
  ```
- **View Logs Since 10 Minutes Ago**:
  ```bash
  journalctl --user -u agent-api --since "10 min ago"
  ```


---

## Configuration Reference

The server is configured via environment variables.

| Environment Variable | Default | Description |
| :--- | :--- | :--- |
| `API_KEY` | *(Optional)* | Legacy single API key; granted default scopes (`jobs,stats`). |
| `API_KEYS` | *(Optional)* | Named API keys with optional scopes: `name:secret[:scope+scope],...`. Scopes: `jobs`, `stats`, `admin`. Defaults to `jobs+stats`. |
| `HOST` | `0.0.0.0` | Server bind IP address. |
| `PORT` | `8090` | Server HTTP port. |
| `TRUSTED_NETWORKS` | `127.0.0.1/32,::1/128,127.0.0.0/8` | Trusted CIDR networks for API key auth bypass when no key header is sent. |
| `DB_PATH` | `./data/jobs.db` | SQLite database filepath. |
| `WORK_ROOT` | `/var/tmp/agent-api/jobs` | Directory for per-job isolated workspaces. |
| `BWRAP_ENABLED` | `1` | Enable Bubblewrap OS sandboxing for `agy` and `claude` (1=true, 0=false). |
| `CLAUDE_CODE_OAUTH_TOKEN` | *(Optional)* | Long-lived token from `claude setup-token`. When set, `claude` jobs and sessions use it instead of the host login, and no other agent receives it. A secret: see [doc/operations.md](doc/operations.md#claude-long-lived-token). |
| `CLAUDE_TOKEN_EXPIRES` | *(Optional)* | Day that token ends (`YYYY-MM-DD`). Read only by `scripts/check-auth-expiry`, which alerts when a token is set without it. |
| `JOB_TIMEOUT` | `120` | Max job execution timeout in seconds. |
| `MAX_CONCURRENT_JOBS` | `3` | Maximum worker concurrency for background jobs. |
| `JOB_RETENTION` | `30d` | Retention window in days for automated purging of old terminal job and session records. |
| `DEFAULT_EFFORT` | *(Optional)* | Default reasoning effort (`low`, `med`, `high`) when requests omit `effort`. |
| `AGY_USAGE_CMD` | `agy -p /usage` | Shell command executed to retrieve raw agy usage TSV. |
| `AGY_QUOTA_TTL_S` | `1800` | In-memory cache TTL for agy quota query in seconds (30m). |
| `SESSION_WORK_ROOT` | `/var/tmp/agent-api/sessions` | Directory tree for isolated warm session workspaces. |
| `SESSION_IDLE_TIMEOUT` | `900` | Inactivity threshold in seconds (15m) before warm session auto-close and workspace reaping. |
| `SESSION_IDLE_MAX` | `3600` | Maximum client-configurable idle timeout in seconds (60m). |
| `SESSION_TURN_TIMEOUT` | `120` | Max execution timeout per individual session turn in seconds. |
| `SESSION_MAX_LIFETIME` | `86400` | Hard wall-clock lifetime cap in seconds (24h) before an idle session expires regardless of activity. |
| `MAX_ACTIVE_SESSIONS` | `10` | Hard cap on total concurrently warm agent subprocesses. |
| `MAX_QUEUED_TURNS_PER_SESSION` | `3` | Maximum pending messages queued on a single session's FIFO lock. |

---

## Authentication, Scopes & Dashboard Gating

### API Key Scopes
Named keys configured in `API_KEYS` support explicit scopes:
- **Format**: `name:secret[:scope+scope],...`
- **Valid Scopes**:
  - `jobs`: Submit, retrieve, list, and cancel caller's own jobs (`/v1/jobs`, `/v1/jobs/{id}`).
  - `stats`: Access metrics, server logs, and the dashboard (`/v1/stats/*`, `/v1/logs`, `/dashboard`).
  - `admin`: Cross-tenant job operations and full administrative controls on the dashboard.
- **Default Scopes**: If no scope suffix is specified in `name:secret`, keys default to `jobs+stats`. Legacy single `API_KEY` also receives `jobs+stats`.

### Loopback Authentication Rule
- Callers connecting from trusted loopback/peer socket IPs (`TRUSTED_NETWORKS`) **without** an `X-API-Key` header receive bypass mode (`key_name="bypass"`, with full permissions `["admin", "jobs", "stats"]`).
- **Strict key evaluation**: If a loopback caller sends an `X-API-Key` header, the request is judged strictly by that key. An invalid key returns **HTTP 401 Unauthorized** (it does not fall back to bypass). A key missing the required scope returns **HTTP 403 Forbidden** (or HTTP 401 for `/dashboard`).
- Requests bearing Cloudflare Tunnel headers (`CF-Connecting-IP`, `CF-Ray`, `CF-Visitor`) always require a valid API key, even if connecting over loopback.

### Dashboard Gating Rule (`/dashboard`)
Access to `/dashboard` requires either:
1. Trusted loopback peer without a key (grants full administrator controls).
2. A valid API key with at least `stats` scope.

When accessed by a key with `stats` scope (without `admin` scope), the dashboard renders in read-only mode, hiding administrative controls (such as canceling or retrying other callers' jobs). Callers without `stats` scope receive **HTTP 401 Unauthorized**.

---

## Endpoint Documentation & Usage Examples

### 1. Server Health Check
`GET /healthz` (No Authentication Required)

```bash
curl -s http://127.0.0.1:8090/healthz | jq .
```

`model_fallbacks` is empty normally. If an agent CLI rejects a model and the job is retried on a sibling, it lists
`"agy:gemini-4-hydrogen-low": {"to": "gemini-4-neon-low", "count": 3, "last_at": 1764600000.0, "direction": "up"}`.
Alert on it (`direction: "up"` means a pricier model). The job row keeps your requested `model` and reports the model
that ran as `effective_model` (null when no fallback happened).

### 2. Submit Text Job (Wait for Completion)
`POST /v1/jobs`

```bash
curl -s -X POST https://agent-api.rela.uy/v1/jobs \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "agent": "agy",
    "prompt": "Reply with exactly: pong",
    "wait": 60
  }'
```

To extract **only the text answer** clean of JSON metadata, pipe to `jq -r .stdout`:

```bash
curl -s -X POST https://agent-api.rela.uy/v1/jobs \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "agent": "agy",
    "prompt": "Reply with exactly: pong",
    "wait": 60
  }' | jq -r .stdout
```

> [!TIP]
> Do **not** use `curl -i` when piping output to `jq`, as HTTP status headers will break JSON parsing. To inspect HTTP response headers alongside a `jq`-parsed body, dump headers to stderr using `curl -s -D /dev/stderr ... | jq .`.

### 3. Attachment Form A: URL Download
`POST /v1/jobs`

```bash
curl -s -X POST https://agent-api.rela.uy/v1/jobs \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "agent": "claude",
    "prompt": "Summarize page 1 of this PDF",
    "attachments": [
      {
        "filename": "paper.pdf",
        "url": "https://arxiv.org/pdf/1706.03762.pdf"
      }
    ],
    "wait": 60
  }' | jq -r .stdout
```

### 4. Attachment Form B: Base64 Payload
`POST /v1/jobs`

```bash
curl -s -X POST https://agent-api.rela.uy/v1/jobs \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "agent": "agy",
    "prompt": "What text is written on this image?",
    "attachments": [
      {
        "filename": "code.png",
        "content_b64": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
      }
    ],
    "wait": 60
  }' | jq -r .stdout
```

### 5. Attachment Form C: Multipart File Upload
`POST /v1/jobs`

```bash
curl -s -X POST https://agent-api.rela.uy/v1/jobs \
  -H "X-API-Key: $AGENT_API_KEY" \
  -F "agent=agy" \
  -F "prompt=What is written on this document?" \
  -F "wait=60" \
  -F "files=@/tmp/m0/doc.pdf" | jq -r .stdout
```

### 6. Trusted Network Auth Bypass (LAN / Tailscale)
`POST /v1/jobs` (No API Key Required for Local Network Callers)

Callers connecting from trusted peer socket IPs (`192.168.87.0/24` or Tailscale `100.64.0.0/10`) skip the `X-API-Key` header requirement:

```bash
curl -s -X POST http://192.168.87.132:8090/v1/jobs \
  -H "Content-Type: application/json" \
  -d '{
    "agent": "agy",
    "prompt": "Reply with exactly: PONG_LAN_BYPASS",
    "wait": 60
  }' | jq -r .stdout
```


### 7. Inspect Caller Identity & Scopes
`GET /v1/me` (Requires any valid API key or trusted loopback)

Returns the authenticated key name and its associated scopes:

```bash
curl -s http://127.0.0.1:8090/v1/me -H "X-API-Key: $AGENT_API_KEY" | jq .
```
```json
{
  "key_name": "rondeau-int-admin",
  "scopes": ["stats"]
}
```

### 8. agy Quota Limits
`GET /v1/stats/agy-quota` (Requires `stats` scope)

Queries CLI usage (`AGY_USAGE_CMD`, default `agy -p /usage`) and returns weekly and 5-hour quota percentages. Results are cached in memory for `AGY_QUOTA_TTL_S` (default 1800s / 30m). **Does NOT create a job record in the database.**

```bash
curl -s http://127.0.0.1:8090/v1/stats/agy-quota -H "X-API-Key: $AGENT_API_KEY" | jq .
```
```json
{
  "available": true,
  "buckets": [
    {
      "group": "Gemini Models",
      "bucket": "Weekly Limit Remaining",
      "period": "weekly",
      "remaining_percent": 80,
      "reset_at": "2026-11-14T06:29:14Z"
    }
  ],
  "fetched_at": "2026-11-11T13:45:00Z"
}
```

### 9. Queue Depth & Redacted Statistics
`GET /v1/stats/queue` (Requires `stats` scope)

Returns high-water mark, queue depth, and running/pending jobs with prompts and arguments strictly redacted to avoid leaking sensitive contents.

```bash
curl -s http://127.0.0.1:8090/v1/stats/queue -H "X-API-Key: $AGENT_API_KEY" | jq .
```

### 10. Consumer Usage Aggregation
`GET /v1/stats/sources?by=key` (Requires `stats` scope)

Aggregates job counts, completions, failures, error rates, and token consumption by API key name (`bypass` for unauthenticated loopback callers):

```bash
curl -s http://127.0.0.1:8090/v1/stats/sources?by=key -H "X-API-Key: $AGENT_API_KEY" | jq .
```
```json
[
  {
    "key_name": "rondeau-int-wpp",
    "jobs": 150,
    "completed": 148,
    "failed": 2,
    "input_tokens": 120500,
    "output_tokens": 45000,
    "total_tokens": 165500,
    "last_seen": 1731360000.0,
    "error_rate": 0.0133
  }
]
```

### 11. Multi-Turn Conversational Sessions (/v1/sessions)
For interactive WhatsApp bots and conversational frontends, `/v1/sessions` maintains warm `bwrap` agent processes across multiple turns with ~99% prompt cache hits. Full documentation lives in [doc/sessions.md](doc/sessions.md).

For local testing without touching `:8090`, use the bundled helper scripts:
```bash
./scripts/dev-server.sh start   # isolated server on 127.0.0.1:8091 + auto-cached key
./scripts/session-cli           # interactive REPL (or ./scripts/session-cli "Hello!")
./scripts/dev-server.sh stop    # clean teardown when finished
```

#### Step 1: Start Session with Turn 1 Prompt & Attachment
```bash
curl -s -X POST https://agent-api.rela.uy/v1/sessions \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "agent": "agy",
    "model": "hydrogen",
    "effort": "med",
    "prompt": "Remember codeword ORBIT-19 and inspect the attached receipt.",
    "attachments": [
      {
        "filename": "receipt.txt",
        "content_b64": "VG90YWw6ICQ0Mi41MA=="
      }
    ],
    "wait": 60
  }' | jq .
```

#### Step 2: Send Turn 2 Follow-Up (Context & Attachment Reused)
```bash
curl -s -X POST https://agent-api.rela.uy/v1/sessions/SESSION_ID/messages \
  -H "X-API-Key: $AGENT_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "What was the total from receipt.txt and what was the codeword?",
    "wait": 60
  }' | jq .
```

#### Step 3: Inspect Session History & Turn Details
```bash
curl -s "https://agent-api.rela.uy/v1/sessions/SESSION_ID?include_turns=true" \
  -H "X-API-Key: $AGENT_API_KEY" | jq .
```

#### Step 4: Explicit Session Close
```bash
curl -s -X DELETE https://agent-api.rela.uy/v1/sessions/SESSION_ID \
  -H "X-API-Key: $AGENT_API_KEY" | jq .
```

---

## Security Posture & Boundary Matrix

### What IS Confined and Hardened
- **Host Filesystem Read & Write Confinement**:
  - `agy` & `claude`: Executed inside unprivileged Bubblewrap (`bwrap`) OS container namespaces. The container uses explicit minimal system mounts (`/usr`, `/bin`, `/sbin`, `/lib`, `/lib64`, `/etc/resolv.conf`, `/etc/ssl`, `/etc/ca-certificates`, `/etc/hosts`), mounting `--tmpfs /home/ubuntu`. Sensitive host files (`~/.ssh/`, `~/.bashrc`, `/etc/passwd`, `/etc/shadow`, `~/.claude/.credentials.json`) do not exist inside the namespace.
  - Workspace attachments (`<work_root>/<job_id>/attachments/`) are explicitly bind-mounted read-write into the job container.
- **Strict Caller Request Lock**: Caller requests are validated with Pydantic `extra="forbid"`. Any payload containing `sandbox`, `tools`, `permissions`, `dangerously_skip_permissions`, or CLI flags returns **HTTP 422 Unprocessable Entity**.
- **Trusted Network Auth Bypass & Tunnel Protection**:
  - Requests from raw peer socket IPs matching `TRUSTED_NETWORKS` (`127.0.0.1/32`, `::1/128`, `127.0.0.0/8`) bypass API key authentication. Adding subnets to `TRUSTED_NETWORKS` grants those networks full auth bypass.
  - Any request carrying Cloudflare Tunnel headers (`CF-Connecting-IP`, `CF-Ray`, `CF-Visitor`) **always requires the API key**, preventing public internet bypass over local tunnel proxies even on loopback connections.
- **Per-Agent Operator Flags (operator-configurable)**: Flags passed to CLI agents come from generic `AGENT_FLAGS_<NAME>` environment variables (`AGENT_FLAGS_AGY`, `AGENT_FLAGS_CLAUDE`). Defaults are configured per agent spec (`--sandbox` for `agy`; `--allowed-tools View,Read --permission-mode dontAsk` for `claude`). Overriding `AGENT_FLAGS_<NAME>` replaces default flags entirely. Note: overriding `AGENT_FLAGS_CLAUDE` without `--allowed-tools` drops claude's default tool restrictions. Legacy `AGY_SANDBOX_FLAGS` is deprecated and ignored.
- **Per-Job Attachment Isolation**: Attachments are stored in isolated per-job directories (`<work_root>/<job_id>/attachments/`) and passed via explicit absolute paths, preventing cross-job contamination.
- **Environment Scrubbing**: Sensitive environment variables (`API_KEY`, secret tokens, credentials) are stripped before subprocess spawning; only essential variables (`HOME`, `PATH`) pass through.

### What is NOT Confined (Explicit Owner Decisions)
- **Outbound Network Access**: Outbound network requests are permitted for `agy` and `claude` so backend model APIs function. `API_KEY` authentication (or trusted LAN peer restriction) is the primary trust boundary.
- **DNS-Rebinding TOCTOU**: Attachment URL downloads validate IP addresses against SSRF blacklists before fetching, but do not pin IPs across DNS re-resolutions.
- **Untested Workspace Writes**: The control test for writing inside the job workspace has never produced a valid verified result, because both test attempts checked for the file after the ephemeral workspace directory was already cleaned up/deleted by the runner upon job completion.


