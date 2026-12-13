# AGENTS.md

Working notes for agents (and humans) making changes to `agent-api`.

## What this service is

A FastAPI job queue that exposes CLI AI agents (`agy`, `claude`) as HTTP-triggered background
jobs. A caller POSTs a prompt; a dispatcher claims the job and runs the agent as a subprocess
under `bubblewrap` confinement; output is stored on the job row and returned to the caller.

It is reachable from the internet through a Cloudflare tunnel that terminates on `127.0.0.1:8090`,
and it is bound to `0.0.0.0`, so it is also reachable on the LAN. **Treat every request as
untrusted.**

## Layout

| Path | What lives there |
| --- | --- |
| `app/main.py` | HTTP surface — every route, and `verify_api_key` (the auth boundary) |
| `app/security.py` | API-key parsing and constant-time comparison; the per-caller limiter |
| `app/config.py` | All settings. `get_settings()` reads env; see the shadowing trap below |
| `app/agents.py` | Per-agent argv construction and the model/effort resolvers |
| `app/sandbox.py` | Pluggable sandbox confinement backends (`bwrap`, `openshell`), allowlist-only OAuth file mounts, and egress policy enforcement |
| `app/runner.py` | Subprocess spawn, sandbox delegation, env scrubbing, timeout/kill, workspace lifecycle and the orphan reaper |
| `app/ratelimit.py` | The 5-layer rate-limit classifier and AIMD concurrency manager |
| `app/dispatcher.py` | The claim/run loop; drives AIMD backoff/recovery |
| `app/attachments.py` | URL fetching, the SSRF guard, filename sanitisation |
| `app/sessions.py` | Warm multi-turn session runtime, stream-json drivers, FIFO lock, idle reaper |
| `app/db.py` | SQLite access. Every job query must be scoped — see Invariants |
| `app/static/dashboard.html` | Unauthenticated monitoring page |
| `policies/openshell-policy.yaml.tmpl` | Declarative NVIDIA OpenShell Landlock filesystem & TLS egress allowlist policy |
| `Dockerfile.sandbox` | Self-contained OpenShell sandbox container image (`agy` + `claude` via official installers) |
| `scripts/setup-openshell.sh` | Provisions the OpenShell CLI/gateway and builds `agent-api-sandbox:latest` |
| `scripts/session-cli` | Stateful Python stdlib CLI & interactive REPL for `/v1/sessions` |
| `scripts/dev-server.sh` | Isolated side-by-side loopback dev server manager (default `:8091`, refuses `:8090`) |
| `doc/sessions.md` | Comprehensive guide and protocol diagrams for warm /v1/sessions |
| `doc/security-review-2026-08-10.md` | Full security review: findings, evidence, what's fixed |

## Running it & Isolated `.worktrees/` Development

```bash
API_KEY=dev .venv/bin/pytest -q            # Run test suite. API_KEY is REQUIRED: without it collection fails
./scripts/dev-server.sh start 8091        # isolated local server
systemctl --user restart agent-api.service # the deployed unit (reads ~/.config/agent-api/env)
```

The deployed service reads its config from `~/.config/agent-api/env`, **not** from anything in
this repo. An explicitly set env var always beats the code default, so changing a default here
does not change the running service until that file is edited and the unit restarted.

**Isolated Worktrees (`.worktrees/`):** Other tools actively rely on the live `agent-api.service`
on `:8090`. When developing or testing new features/integrations:
- Create an isolated git worktree inside `.worktrees/<name>` (e.g., `git worktree add .worktrees/my-feature -b feat/my-feature`). `.worktrees/` is gitignored so it never dirties `git status`.
- Use `./scripts/dev-server.sh start <port>` from the worktree on an alternate port. The script configures its own database and workspace paths.
- If starting the server manually, use an alternate port and database, and set `SESSION_WORK_ROOT` to a dedicated directory owned by the development server user. Startup cleanup sweeps that tree and can delete live session workspaces if the path is shared. **Never take down `:8090`** during development.

## Rate-limit classification (`app/ratelimit.py`)

`is_rate_limit_error()` decides whether a failed job should be retried with backoff. It is a
5-layer classifier, and the ordering is load-bearing:

1. `exit_code == 0` with non-empty stdout is **success** — never rate-limited, whatever the text says.
2. If stdout parses as a JSON dict with `status == "SUCCESS"`, it is not rate-limited.
3. Otherwise strip the `response` key from the envelope before any pattern matching.
4. Apply the regex patterns to **stderr, error, and envelope metadata only**.
5. Only if stdout was unparseable *and* `exit_code != 0`, fall back to scanning raw stdout.

**Never regex-scan the `response` payload.** It holds agent output — OCR text, prices like
`$ 429,00`, addresses like `AV ITALIA 4429` — and matching against it turns the agent's own
output into a control-flow signal, causing endless retries of successful jobs. The bare `429`
pattern is word-bounded for the same reason. This is the same principle as the argv rule below:
untrusted content is data, never a control signal.

## Workspace lifecycle

Job workspaces live under `WORK_ROOT` (`/var/tmp/agent-api/jobs/<job_id>`). Deletion is
**deferred while a job still has retries left**, so evidence survives for diagnosis, and
`sweep_orphaned_workspaces()` reaps directories with no live job on startup and on a retention
sweep (`min_age_seconds` guards against racing a job that is mid-setup). Consequence worth
holding in mind: caller-supplied attachments persist on disk longer than one job run.

## Multi-turn sessions (/v1/sessions)

Warm multi-turn sessions run long-lived agent processes sleeping on `stdin` inside `bwrap`:
- **Workspace separation**: Warm sessions live under `SESSION_WORK_ROOT` (`/var/tmp/agent-api/sessions/<session_id>`).
  `WORK_ROOT` sweeps and `SESSION_WORK_ROOT` sweeps are strictly isolated and never touch each other's trees.
- **Wire format & cumulative usage**: `agy` emits nested `{"event": "result", "result": {"status": "SUCCESS", "usage": ...}}`.
  The driver parses inside `result.result` and computes per-turn token deltas by subtracting previous cumulative usage.
- **Stdio limits & draining**: `proc.stdout` uses a 16 MiB line limit; `proc.stderr` is drained continuously into a 200-item
  rolling deque by `_drain_stderr` to prevent child pipe deadlocks. Stderr is wiped at the start of each turn.
- **Pure in-memory tmpfs state**: Agent state (`brain`, `conversations`, `.claude`) is hosted in RAM via `--tmpfs`, completely
  destroyed when the process group terminates on idle expiration or explicit close. Attachments live under `<session_ws>/attachments`.

## Security invariants — do not regress these

These are the properties the 2026-08 review established. Each was a real finding; breaking one
re-opens it.

1. **No caller string reaches a subprocess argv.** `model` and `effort` are resolved against the
   literal sets in `app/agents.py` and only the matched literal is used. Never interpolate request
   data into argv, and never build a command string for a shell — spawning is
   `create_subprocess_exec(*argv)` and must stay that way.
2. **Job queries are scoped to the caller.** `get_job`, `list_jobs` and `cancel_job` take
   `api_key_name` and enforce ownership *in SQL*. A named key must only see its own jobs and must
   get `404` (never `403`) for someone else's, so job IDs are not an existence oracle. `bypass` is
   deliberately unscoped — it is the local admin identity.
3. **No credential is ever a default.** `get_settings()` must not substitute a literal key when
   none is configured.
4. **`TRUSTED_NETWORKS` defaults to loopback only.** Adding a network here is equivalent to
   publishing an API key to that network. The default, the installer heredoc, `.env.example` and
   the docs must agree.
5. **Confinement fails closed.** With `BWRAP_ENABLED=1` and `ALLOW_UNCONFINED=0`, a missing
   `bwrap` must raise and abort the job before any process is spawned.
6. **Only key *names* are logged, never key values.**
7. **The SSRF guard validates every redirect hop** before the request is sent, and attachment size
   limits are enforced per-chunk while streaming — never from a `Content-Length` the remote
   supplied.
8. **Agent output is data, never a control signal** — see the classifier rule above.

## Traps this codebase has bitten people with

- **`config.py` has two defaults per setting and the second one wins.** The `Settings` field
  default (top of file) is shadowed by the explicit `os.environ.get(NAME, fallback)` in
  `get_settings()`. Editing the field default alone changes nothing at runtime — and leaves the
  two disagreeing, which is worse than either. Change both, or neither.
- **Settings that nothing reads.** `EGRESS_RESTRICT` and `CLAUDE_DISALLOWED_TOOLS` are defined and
  documented but never consulted (F6/F7). Before relying on a setting, grep for it in `app/` — a
  control that silently does nothing is worse than an absent one. Don't add another.
- **Resolved values are persisted, then re-fed to the builder.** `main.py` stores the resolved
  `model`/`effort` on the job row and `run_job` passes that row back into the argv builder. Store a
  default where the caller supplied nothing and you pin every job to it. (The model fallback therefore
  writes `effective_model`, never `model`.)
- **The job's own output is an exfiltration channel.** `stdout`/`stderr` are columns on the job row
  and are returned to the caller. Anything the agent can read, it can return. Egress filtering does
  not close that path.
- **`agy` 1.3.5 model and effort contract.** In `agy` 1.3.5, combining a tiered model name
  (e.g., `gemini-4-hydrogen-low`) with a non-matching `--effort` is a hard error (exit 1).
  `build_agy_argv` enforces conflict-free emission: when `--effort` is explicitly supplied, any
  trailing `-low`/`-medium`/`-high` suffix is stripped from the model name before emission. Bare base
  names (e.g., `gemini-4-hydrogen`, `gemini-4-neon`, `claude-sonnet-5-5`, `gpt-oss-120b`) are valid at
  runtime even though `agy models` lists only tiered names. Additionally, global `agy --help` advertises
  `xhigh` and `max` efforts, but every current model rejects them (exit 1), so supported efforts remain
  `low|medium|high`. Note also that the `agy` allowlist reaches `claude-opus-5-5` and `gemini-4-neon`,
  which are significantly more expensive than the gemini-4-hydrogen default, and fuzzy resolution can land
  a caller on one of them if similar names are requested. The cheapest-first ordering of both model lists
  (`VALID_AGY_MODELS` and `VALID_CLAUDE_MODELS`) is load-bearing for cost safety: `resolve_model` uses a
  cheapest-wins tie-break among candidates scoring within 0.10 of the best fuzzy match.
- **`agy` file-based token storage vs `gnome-keyring-daemon` (D-Bus migration trap).** Inside
  `bwrap`, `/run/user/<uid>/bus` is not mounted and `~/.gemini` is `--ro-bind`. `agy` reads
  `~/.gemini/antigravity-cli/antigravity-oauth-token` and uses its `refresh_token` to mint a fresh
  `access_token` in memory on every invocation (ignoring the read-only filesystem warning when
  saving). However, on hosts running `gnome-keyring-daemon` (`org.freedesktop.secrets` on
  `/run/user/<uid>/bus`), any `agy` process spawned *outside* `bwrap` without `SSH_CONNECTION` set
  will detect D-Bus, switch to OS Keyring storage, and `composite_token_storage.go` will
  **migrate and delete** `antigravity-oauth-token` from disk — immediately breaking all subsequent
  `bwrap` jobs with `Authentication required`. Consequently:
  1. `build_scrubbed_env()` in `app/runner.py` strips `DBUS_SESSION_BUS_ADDRESS` and explicitly
     sets `SSH_CONNECTION="1"` (forcing `Using file-based token storage because SSH session detected`).
  2. Every `agy` subprocess — including `get_agy_quota()` in `app/agy_quota.py` — **must** pass
     `env=build_scrubbed_env(settings)`.
  3. On desktop hosts, initial `agy` login or local terminal invocations must run with
     `SSH_CONNECTION=1`.
- **Model fallback (per agent).** Each `AgentSpec` declares `models` (cheapest-first allowlist) and
  `unknown_model_markers`; empty means no fallback for that agent (the only opt-out; there is no global
  setting). If the CLI rejects the model (marker matched on stderr/error only, never stdout), `run_job` retries
  once on `next_fallback_model`: same provider prefix and tier, the nearest family *after* the failed one in
  list order (one step up, never a silent downgrade), else the nearest before it. Examples: hydrogen-low ->
  neon-low (up), neon-low -> hydrogen-low (down). The failed model is read from the argv actually sent, so a
  CLI that was given no `--model` gets no fallback. `jobs.model` is **never** overwritten (that would pin
  retries, see the trap above); the model that ran goes in `jobs.effective_model` (NULL = as requested,
  cleared at every claim) and stats group by `COALESCE(effective_model, model)`. The fallback is skipped if the
  job was canceled meanwhile, and its run gets only the remaining part of the job's timeout. Signals: a
  `MODEL_FALLBACK ... direction=up|down` WARNING log and `model_fallbacks` in `/healthz` keyed `agent:model`
  (`to`, `count`, `last_at`, `direction`). Watchdogs should alert on a non-empty `model_fallbacks`, especially
  `direction=up` (cost): the job succeeds, so that is the only sign a model has died. One hop only; counters
  reset on restart; `/v1/sessions` has no fallback yet.
- **Virtualenv dependency residual drift.** `requirements.txt` and `requirements-dev.txt` define
  the exact runtime closure. The running host virtualenv retains residual extra packages (such as
  `gTTS`, `pillow`, `reportlab`, `requests`, `urllib3`, `charset-normalizer`,
  `backports.asyncio.runner`) which are not imported anywhere in `app/`, `tests/` or `scripts/`.
  Do not treat these extras as dependencies or add them to the requirements files.

## Open findings

Tracked in `doc/security-review-2026-08-10.md`. Fixed: F1, F2, F4, F8. Still open:

- **F5 (High, risk accepted)** — the host's `~/.gemini` is bind-mounted read-only into the sandbox,
  so `antigravity-oauth-token` *and* `history.jsonl` are readable by a prompt-injected job on the
  default `agy` path, which also has outbound network and whose output is returned to the caller.
  The operator accepted this (2026-09-06) on the basis that the token is subscription-scoped.
  The shipped default flags (`--sandbox` for `agy`) live in `AgentSpec.default_flags` in `app/agents.py`,
  and operators can configure per-agent flag overrides via `AGENT_FLAGS_<NAME>` environment variables
  (e.g., `AGENT_FLAGS_AGY="--sandbox --dangerously-skip-permissions"`). Legacy `AGY_SANDBOX_FLAGS` is deprecated and ignored.
- **F6 (Medium)** — `EGRESS_RESTRICT` is documented as the mitigation for the project's own top
  accepted risk and is read nowhere; `--share-net` is unconditional.
- **F7 (Low)** — `CLAUDE_DISALLOWED_TOOLS` is ignored; `build_claude_argv` hardcodes
  `--allowed-tools View,Read`.
- **F9 (Low)** — `scripts/install.sh` writes the generated key before `chmod 0600`.

## Conventions

- Match the surrounding style; no drive-by refactors in a fix.
- Security-relevant changes get a regression test (see `tests/test_api.py`).
- Claim a behaviour only with evidence: the exact command, its complete output, and its exit code.
  "Tests pass" is not evidence; the run output is.
