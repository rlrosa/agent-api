# Multi-Turn Warm Sessions (`/v1/sessions`)

## Overview & Architecture

`agent-api` provides two parallel execution surfaces:
1. **One-Shot Jobs (`/v1/jobs`)**: An asynchronous background job queue designed for non-interactive batch document processing and OCR. Each job spawns a fresh `bwrap` subprocess, executes a single prompt, persists the output in SQLite, and cleans up the workspace.
2. **Warm Conversational Sessions (`/v1/sessions`)**: An interactive, multi-turn execution surface designed for conversational frontends (e.g. WhatsApp, Slack, web chat). A single `bwrap` subprocess remains running in the background while sleeping at 0% CPU on `stdin`. Successive turns reuse the warm subprocess and in-memory LLM state, achieving ~99% prompt cache hits without re-uploading attachments or re-transmitting conversation history.

```mermaid
flowchart LR
    Ingress["Client Request (WhatsApp / API)"] --> Auth["Auth Boundary (verify_api_key)"]
    Auth --> SurfaceSplit{"Target Surface"}

    subgraph JobsSurface ["One-Shot Jobs Surface (/v1/jobs)"]
        SurfaceSplit -->|"POST /v1/jobs"| JobQueue["SQLite Job Queue"]
        JobQueue --> Dispatcher["Dispatcher Workers"]
        Dispatcher --> BwrapJob["bwrap Subprocess (Fresh per Job)"]
        BwrapJob --> WorkRoot["WORK_ROOT (/var/tmp/agent-api/jobs)"]
    end

    subgraph SessionsSurface ["Warm Sessions Surface (/v1/sessions)"]
        SurfaceSplit -->|"POST /v1/sessions"| SessMgr["SessionManager (In-Memory Pool)"]
        SessMgr --> LiveSess["LiveSession (Warm Subprocess)"]
        LiveSess --> StdinPipe["proc.stdin Sleep (0% CPU)"]
        LiveSess --> SessWork["SESSION_WORK_ROOT (/var/tmp/agent-api/sessions)"]
        SessMgr --> Reaper["15m Idle Reaper"]
    end

    Auth -.-> SharedAuth["Shared Auth Scopes & Rate Limiting"]
    SurfaceSplit -.-> Resolvers["Shared resolve_model & resolve_effort"]
    SurfaceSplit -.-> SSRF["Shared SSRF Guard & Attachment Materialization"]
```

---

## Multi-Turn Conversation & Prompt Cache Flow

In chat applications such as WhatsApp bots, users submit sequential messages and attachments over an extended dialogue. With warm sessions:
- **Turn 1**: The client creates a session with `POST /v1/sessions`, optionally supplying an initial prompt, model (`"hydrogen"`), effort (`"low"` or `"med"`), and attachments (e.g. an invoice image or receipt). The session is allocated an isolated directory in `SESSION_WORK_ROOT/<session_id>/`, starts `bwrap`, materializes files into `attachments/`, and runs Turn 1.
- **Turn 2+**: When the user follows up via `POST /v1/sessions/<session_id>/messages`, the prompt is written directly to the warm process's `stdin`. The LLM agent reads the existing attachments on disk and leverages server-side prompt cache tokens, reducing turn latency and token consumption by up to 90–99%.
- **Double-Text Handling**: A per-session FIFO lock serializes overlapping incoming messages. If a user double-texts before Turn 1 finishes, Turn 2 queues behind it safely up to `MAX_QUEUED_TURNS_PER_SESSION`.
- **Idle Auto-Close**: An automated idle reaper checks `last_active_at`. If no message arrives within `SESSION_IDLE_TIMEOUT` (default 15 minutes), the process is signaled with `EOF`, terminated, and its workspace reaped.

```mermaid
sequenceDiagram
    autonumber
    actor User as WhatsApp User
    participant Bot as WhatsApp Bot Service
    participant API as agent-api (/v1/sessions)
    participant Agent as Warm bwrap CLI (agy/claude)
    participant Disk as SESSION_WORK_ROOT

    User->>Bot: "Here is my receipt. Check total." (Image attached)
    Bot->>API: POST /v1/sessions (prompt, note.jpg, effort="med")
    API->>Disk: Create workspace and save attachments/note.jpg
    API->>Agent: Spawn bwrap agy --input-format stream-json
    Agent-->>API: Stream NDJSON response (Turn 1 complete)
    API-->>Bot: 200 OK (response: "Total is $42.50", turn_count=1)
    Bot-->>User: "Total is $42.50"
    Note over Agent: Sleeping on stdin (0% CPU)

    User->>Bot: "What was the sales tax on that?"
    Bot->>API: POST /v1/sessions/{id}/messages (prompt only, NO re-upload)
    API->>Agent: Write NDJSON prompt to proc.stdin
    Note over Agent: Reuses cached prompt and local attachments/note.jpg
    Agent-->>API: Stream NDJSON response (~99% cached tokens)
    API-->>Bot: 200 OK (response: "Tax was $3.50", turn_count=2)
    Bot-->>User: "Tax was $3.50"

    Note over API,Agent: 15 minutes of inactivity elapses
    API->>Agent: Close stdin (EOF) and terminate process group
    API->>Disk: Reap /var/tmp/agent-api/sessions/{id}
    Note over API: Session state marked expired in SQLite
```

---

## Session State Machine

The session lifecycle transitions through the following formal states:

```mermaid
stateDiagram-v2
    [*] --> starting: POST /v1/sessions (spawn bwrap)
    starting --> idle: Spawn complete / Turn completed (200 OK or 201 Created)
    starting --> failed: Spawn failed / Process crashed (500 Error)

    idle --> busy: Turn starts (POST /messages or queued turn)
    busy --> idle: Turn completed successfully (200 OK)
    busy --> failed: Child process crashed / timeout (500 / 504)

    idle --> expired: Idle timeout elapsed without new message
    idle --> closed: Explicit DELETE /v1/sessions/{id} (200 OK)
    busy --> closed: Explicit DELETE /v1/sessions/{id} (200 OK)

    expired --> [*]: Workspace reaped from disk
    closed --> [*]: Workspace reaped from disk
    failed --> [*]: Workspace reaped from disk
```

### HTTP Status Code Semantics
- **`200 OK`**: Synchronous turn execution completed; returns session summary and `latest_turn`.
- **`201 Created`**: Spawn-only creation (`POST /v1/sessions` without prompt or with whitespace prompt). Session spawned in `"idle"` state.
- **`202 Accepted`**: Background turn execution (`wait=0` or `wait` seconds elapsed while turn continues in background).
- **`400 Bad Request`**: Invalid JSON body, empty message prompt, unknown/unavailable agent, or attachment validation failure.
- **`404 Not Found`**: Session does not exist or belongs to another API key tenant (Security Invariant #2).
- **`409 Conflict`**: Message posted to an inactive session (`expired`, `closed`, or `failed`). Signals the WhatsApp bot to spawn a fresh session.
- **`422 Unprocessable Content`**: Request payload contains unknown fields (`extra="forbid"`).
- **`429 Too Many Requests`**: `MAX_ACTIVE_SESSIONS` reached (system-wide) or `MAX_QUEUED_TURNS_PER_SESSION` reached (per-session).
- **`503 Service Unavailable`**: Underlying agent CLI authentication/OAuth login is missing or expired (`Authentication required` / `Not logged in`). Dead session is closed immediately.
- **`504 Gateway Timeout`**: Turn execution exceeded `turn_timeout` (process killed, session marked `"failed"`).

---

## Stream Driver & Pipe Topology

CLI agents run inside `bwrap` with bidirectional stdio pipes. The driver normalizes JSON differences between `agy` and `claude`.

```mermaid
flowchart TD
    ClientTurn["Turn Request (prompt + attachments)"] --> Lock["LiveSession FIFO Async Lock"]
    Lock --> DriverFormat["Driver.format_prompt(composed_prompt)"]

    subgraph ProcessPipes ["Subprocess Stdio Topology"]
        DriverFormat --> Stdin["proc.stdin (NDJSON stream)"]
        Stdin --> WarmCLI["Warm CLI Agent (bwrap namespace)"]
        WarmCLI --> Stdout["proc.stdout (16 MiB StreamReader)"]
        WarmCLI --> Stderr["proc.stderr (Continuous _drain_stderr Loop)"]
    end

    subgraph Drivers ["Protocol Drivers"]
        Stdout --> AgyDriver["AgyStreamDriver (event: init / step_update / result)"]
        Stdout --> ClaudeDriver["ClaudeStreamDriver (type: system / stream_event / user / result)"]
        AgyDriver --> UsageMath["Cumulative Usage Subtraction (in, out, cached)"]
        ClaudeDriver --> CostMath["Upstream total_cost_usd Delta"]
    end

    Stderr --> StderrBuf["Per-Turn Stderr Buffer (deque maxlen=200)"]
    UsageMath --> TurnResult["Turn Result Envelope"]
    CostMath --> TurnResult
    StderrBuf --> Classifier["Rate-Limit Classifier (on failure only)"]
    TurnResult --> ClientResp["HTTP 200 OK Response"]
```

### Stdio Safety Guarantees
1. **16 MiB Line Reader**: `proc.stdout` uses an explicit 16 MiB limit (`asyncio.StreamReader(limit=16 * 1024 * 1024)`) so large multi-turn JSON payloads never trigger `LimitOverrunError`.
2. **Continuous Stderr Draining**: Background task `_drain_stderr` consumes stderr continuously in 4 KiB chunks into a rolling deque (`maxlen=200`). This prevents pipe buffer exhaustion and deadlock if an agent emits verbose diagnostic logs.
3. **Per-Turn Stderr Isolation**: The buffer is cleared at the start of each turn (`live.stderr_buffer.clear()`) so previous turn warnings never pollute subsequent turn rate-limit checks.
4. **Data vs. Control Flow**: Response payloads are data, never control signals. Rate-limit checks scan stderr and error metadata only, never agent responses (Security Invariant #8).

---

## SQLite Database Schema

Sessions and turns are persisted in SQLite, providing full auditability and multi-tenant isolation.

```mermaid
erDiagram
    SESSIONS ||--o{ SESSION_TURNS : "executes"
    SESSIONS {
        text id PK "UUID4 primary key"
        text api_key_name "Tenant owner ('default', 'bypass', or key name)"
        text agent "agy | claude"
        text model "Pinned resolved literal"
        text effort "low | medium | high"
        text status "starting | idle | busy | expired | closed | failed"
        int turn_count "Total completed turns"
        int total_attachment_bytes "Cumulative file size across all turns"
        int input_tokens "Cumulative input tokens"
        int output_tokens "Cumulative output tokens"
        int cached_tokens "Cumulative cached prompt tokens"
        int total_tokens "Cumulative total tokens"
        real cost_usd "Cumulative estimated USD cost"
        real created_at "Epoch timestamp"
        real last_active_at "Epoch timestamp driving 15m idle reaper"
        real closed_at "Epoch timestamp of termination"
        text metadata "Arbitrary JSON metadata"
    }
    SESSION_TURNS {
        text id PK "UUID4 primary key"
        text session_id FK "References SESSIONS(id)"
        int turn_index "Zero-indexed sequential turn counter"
        text status "running | completed | failed"
        text prompt "User prompt submitted for this turn"
        text response "Agent response text"
        text stderr "Captured stderr diagnostics for this turn"
        text error "Error message if turn failed"
        int input_tokens "Delta input tokens consumed in this turn"
        int output_tokens "Delta output tokens produced in this turn"
        int cached_tokens "Cache read tokens used in this turn"
        int total_tokens "Delta total tokens in this turn"
        real cost_usd "Delta cost for this turn"
        real created_at "Turn submission timestamp"
        real started_at "Turn execution start timestamp"
        real finished_at "Turn execution finish timestamp"
    }
```

---

## HTTP Endpoint Reference

All routes require authentication via `X-API-Key` or trusted loopback bypass with the `jobs` scope.

### 1. Create Warm Session (`POST /v1/sessions`)
Spawns a new warm agent process. Accepts JSON or `multipart/form-data`.

**Request Body (JSON)**:
```json
{
  "agent": "agy",
  "model": "hydrogen",
  "effort": "low",
  "prompt": "Remember secret code DELTA-7 and analyze invoice.pdf",
  "attachments": [
    {
      "filename": "invoice.pdf",
      "content_b64": "JVBERi0xLjQK..."
    }
  ],
  "idle_timeout": 900,
  "turn_timeout": 120,
  "wait": 60,
  "metadata": {"user_id": "whatsapp:+1234567890"}
}
```

**Response (`200 OK` when `prompt` provided and executed)**:
```json
{
  "id": "e3b0c442-98fc-1c14-9afb-4c8996fb9242",
  "agent": "agy",
  "model": "gemini-4-hydrogen-low",
  "effort": "low",
  "status": "idle",
  "turn_count": 1,
  "total_attachment_bytes": 102400,
  "input_tokens": 450,
  "output_tokens": 85,
  "cached_tokens": 0,
  "total_tokens": 535,
  "cost_usd": 0.000395,
  "created_at": 1700000000.0,
  "last_active_at": 1700000005.0,
  "expires_at": 1700000905.0,
  "latest_turn": {
    "id": " turn-uuid-1",
    "turn_index": 0,
    "status": "completed",
    "response": "I have reviewed invoice.pdf and remembered code DELTA-7.",
    "input_tokens": 450,
    "output_tokens": 85,
    "cached_tokens": 0,
    "cost_usd": 0.000395
  }
}
```

If `prompt` is omitted or whitespace, returns `201 Created` with `status: "idle"`, `turn_count: 0`, and `latest_turn: null`.

### 2. Send Follow-Up Message (`POST /v1/sessions/{id}/messages`)
Sends a follow-up turn to an active session. Reuses existing context and attachments.

**Request Body (JSON)**:
```json
{
  "prompt": "What was the total amount on the invoice?",
  "wait": 60
}
```

**Response (`200 OK`)**:
```json
{
  "id": "e3b0c442-98fc-1c14-9afb-4c8996fb9242",
  "status": "idle",
  "turn_count": 2,
  "cached_tokens": 450,
  "latest_turn": {
    "turn_index": 1,
    "status": "completed",
    "response": "The total amount on invoice.pdf is $1,250.00.",
    "input_tokens": 45,
    "output_tokens": 20,
    "cached_tokens": 450,
    "cost_usd": 0.0000625
  }
}
```

### 2a. Streamed Follow-Up (`POST /v1/sessions/{id}/messages?stream=true`)
The same request (JSON or multipart), with `?stream=true`. The answer is a `text/event-stream` (SSE)
that reports progress while the turn runs and ends with the same envelope as the `200` above.

- **Before the turn is admitted** the answer is a plain HTTP error, not a stream: `404` unknown
  session, `409` closed/expired/failed, `429` queue full, `400`/`422` bad body.
- **`wait` does not apply.** The stream stays open for the whole turn, bounded by `turn_timeout`.
- **The non-stream path is unchanged.**

**Events** (one JSON object per `data:` line):

| `event:` | `data` | When |
| --- | --- | --- |
| `turn` | `{"session_id", "turn_id", "turn_index"}` | First, as soon as the turn is admitted. |
| `status` | `{"state": "running"}` | The turn got the session lock (after any queued turns ahead of it). |
| `text_delta` | `{"text": "..."}` | A piece of the agent's answer. Concatenate them to show partial text. |
| `step` | `{"kind": "tool", "state": "started" \| "done" \| "error", "id"?, "name"?}` | A tool call starts or ends. `id` pairs the two; `name` is the tool's name. |
| `gap` | `{"dropped": N}` | The reader fell more than 2000 events behind and N progress events were dropped. Sent once, just before the final event (not where the drop happened). The final event still has the full answer. |
| `result` | the `200` envelope (session + `latest_turn`) | Last event of a successful turn. |
| `error` | `{"status_code", "detail"}` | Last event of a failed turn. `status_code` is what the non-stream path would have answered (`500`, `503` auth, `504` timeout, `409` closed meanwhile). |

A `: keepalive` comment line is sent every 15 s of silence so proxies (Cloudflare tunnel) keep the
connection open. Ignore it.

```text
event: turn
data: {"session_id":"f0e13154-…","turn_id":"ba0fe796-…","turn_index":1}

event: status
data: {"state":"running"}

event: text_delta
data: {"text":"Lakes are tranquil bodie"}

event: text_delta
data: {"text":"s of inland water…"}

event: result
data: {"id":"f0e13154-…","status":"idle","turn_count":2,"latest_turn":{"response":"Lakes are tranquil bodies of inland water…", …}}
```

**Rules for clients**

- **`result` is the answer; deltas are a preview.** With `claude`, text written before a tool call
  is streamed but is not part of the final `response`. Replace the preview with
  `latest_turn.response` when `result` arrives.
- **Progress is best-effort.** A CLI line the server cannot map is skipped; it never fails the turn.
- **Progress events are data, never control signals.** The server never reads them back
  (Security Invariant #8), and clients should not branch on their text either.
- **Disconnects do not cancel the turn.** If the client goes away, the turn keeps running and is
  persisted as usual. Read it back with `GET /v1/sessions/{id}?include_turns=true`: the `turn_id`
  from the first event identifies it. The session stays `busy` until it finishes.

Where the events come from:

| Agent | Text deltas | Tool steps |
| --- | --- | --- |
| `agy` | `step_update` with `step_type: agent_response` and `text_delta` | `step_update` with `step_type: tool` (`ACTIVE` → `started`, `DONE` → `done`, `ERROR` → `error`) |
| `claude` | `stream_event` `content_block_delta` / `text_delta` (needs `--include-partial-messages`, always passed for sessions) | `stream_event` `content_block_start` / `tool_use` → `started`; `user` `tool_result` → `done` / `error` |

Only top-level `claude` activity is forwarded (`parent_tool_use_id` null): sub-agent output is
not part of the answer.

### 3. Inspect Session (`GET /v1/sessions/{id}`)
Retrieves session details and optionally full turn history.

**Parameters**:
- `include_turns` (query boolean, default `false`): Include all historical turns.

### 4. List Active Sessions (`GET /v1/sessions`)
Lists sessions belonging to the caller's tenant.

**Parameters**:
- `status` (query string, optional): Filter by `idle`, `busy`, `expired`, etc.
- `limit` (query int, default `50`).

### 5. Close Session (`DELETE /v1/sessions/{id}`)
Terminates the warm `bwrap` process group immediately and reaps its workspace. Idempotent.

---

## Interactive Local Testing (`scripts/dev-server.sh` & `scripts/session-cli`)

Two zero-dependency helper scripts live in `scripts/` for interactive testing without disturbing the deployed `:8090` service:

- **`scripts/dev-server.sh`**: Starts/stops an isolated loopback `uvicorn` instance (default `127.0.0.1:8091`, refusing `8090`) backed by `/tmp/agent-api-dev-8091/` (`SSH_CONNECTION=1`, `BWRAP_ENABLED=1`) and automatically seeds `~/.cache/agent-api/session-cli.json` (`0600`).
- **`scripts/session-cli`**: Stateful Python 3 client & interactive REPL that caches `url`, `api_key`, and the active `session_id` in `~/.cache/agent-api/session-cli.json` (defaulting to `http://127.0.0.1:8090` when no dev server is active).

### 0. Spin Up (and Tear Down) a Side-by-Side Test Server
```bash
./scripts/dev-server.sh start          # starts 127.0.0.1:8091 & configures session-cli
./scripts/dev-server.sh status         # check PID & /healthz
./scripts/dev-server.sh logs           # view recent server logs
./scripts/dev-server.sh stop           # closes sessions, stops :8091, wipes /tmp dir, resets URL to :8090
```

### 1. Interactive REPL Mode (`telnet`-style live chat)
Run with no arguments to attach to the cached warm session (or spawn a fresh one):
```bash
./scripts/session-cli
# Commands inside REPL:
#   /status                        Show live server health & idle countdown
#   /history                       Show all turns in the session
#   /attach ./receipt.jpg <prompt> Upload a local file with your turn
#   /new agy hydrogen med             Start a fresh session with new model/effort
#   /close                         Kill remote session & reap workspace
#   /quit (or Ctrl+D)              Exit REPL while keeping session warm
```

### 2. Repeated One-Shot CLI Mode
Each invocation automatically reuses the cached `session_id` (and transparently opens a fresh session if the previous one expired after 15m idle):
```bash
# Save target server & key once (if not already pre-configured):
./scripts/session-cli --url http://127.0.0.1:8091 --key "$AGENT_API_KEY" --save-config

# Turn 1 (spawns warm session & caches session_id):
./scripts/session-cli "Remember codeword MANGO-42"

# Turn 2 (reuses cached session_id):
./scripts/session-cli "What codeword did I tell you?"

# Attach a local file on any turn:
./scripts/session-cli -f ./invoice.pdf "What is the total?"

# Print the answer as it is generated (SSE; tool steps go to stderr):
./scripts/session-cli --stream "Summarize the invoice"

# Inspect or close:
./scripts/session-cli --status
./scripts/session-cli --close
```

---

## WhatsApp Bot Integration Guide

A conversational bot (e.g. Baileys, WhatsApp Business API, Twilio) should implement the following state caching pattern:

```javascript
// Example Node.js WhatsApp session handler
async function waitForTurnResult(sessionId, data) {
  if (data.latest_turn && data.latest_turn.status === "completed") {
    return data.latest_turn.response;
  }
  const targetTurnId = data.submitted_turn_id;
  if (!targetTurnId) {
    throw new Error("202 response missing submitted_turn_id");
  }
  for (let i = 0; i < 60; i++) {
    await new Promise((r) => setTimeout(r, 1500));
    let cursor = null;
    let lastSession = null;
    let match = null;
    do {
      const qs = cursor !== null
        ? `?include_turns=true&turns_limit=200&after_turn=${cursor}`
        : "?include_turns=true&turns_limit=200";
      const poll = await api.get(`/v1/sessions/${sessionId}${qs}`);
      lastSession = poll.data;
      const turns = lastSession.turns || [];
      match = turns.find((t) => t.id === targetTurnId) || null;
      if (match) break;
      cursor = lastSession.turns_has_more && lastSession.next_after_turn !== null
        ? lastSession.next_after_turn
        : null;
    } while (cursor !== null);

    if (match && match.status === "completed") return match.response;
    if (match && match.status === "failed") throw new Error(match.error || "Turn failed");
    if (lastSession && ["failed", "closed", "expired"].includes(lastSession.status)) {
      throw new Error(lastSession.error || `Session ${lastSession.status}`);
    }
  }
  throw new Error("Timed out polling for session turn completion");
}

async function extractSessionReply(sessionId, res) {
  if (res.status === 201) {
    return "Attachment saved to session — send a prompt to analyze it.";
  }
  if (res.status === 202) {
    return await waitForTurnResult(sessionId, res.data);
  }
  return res.data.latest_turn.response;
}

async function handleUserMessage(chatId, text, mediaAttachment) {
  let sessionId = await cache.get(`session:${chatId}`);

  if (!sessionId) {
    // 1. First turn: create new session
    const res = await api.post("/v1/sessions", {
      agent: "agy",
      model: "hydrogen",
      effort: "low",
      prompt: text,
      attachments: mediaAttachment ? [mediaAttachment] : []
    });
    sessionId = res.data.id;
    await cache.set(`session:${chatId}`, sessionId, 15 * 60); // 15m TTL
    return await extractSessionReply(sessionId, res);
  }

  // 2. Subsequent turn: send message to existing session
  try {
    const res = await api.post(`/v1/sessions/${sessionId}/messages`, {
      prompt: text,
      attachments: mediaAttachment ? [mediaAttachment] : []
    });
    await cache.expire(`session:${chatId}`, 15 * 60); // refresh TTL
    return await extractSessionReply(sessionId, res);
  } catch (err) {
    if (err.response && err.response.status === 409) {
      // 3. Session expired or closed: seamlessly start a fresh session
      const freshRes = await api.post("/v1/sessions", {
        agent: "agy",
        model: "hydrogen",
        effort: "low",
        prompt: text,
        attachments: mediaAttachment ? [mediaAttachment] : []
      });
      await cache.set(`session:${chatId}`, freshRes.data.id, 15 * 60);
      return await extractSessionReply(freshRes.data.id, freshRes);
    }
    throw err;
  }
}
```

---

## Operational Tuning & Capacity Planning

Configure the following environment variables in `~/.config/agent-api/env`:

| Setting | Default | Description | Recommended Production Setting |
| :--- | :--- | :--- | :--- |
| `SESSION_WORK_ROOT` | `/var/tmp/agent-api/sessions` | Isolated directory tree for warm session workspaces. Must NOT overlap `WORK_ROOT`. | Dedicated tmpfs or fast NVMe partition. |
| `SESSION_IDLE_TIMEOUT` | `900` (15 min) | Inactivity threshold before warm process termination and workspace reaping. | `600` to `1200` seconds based on user interaction patterns. |
| `SESSION_IDLE_MAX` | `3600` (60 min) | Maximum allowed `idle_timeout` configurable by client requests. | `1800` to `3600` seconds. |
| `SESSION_TURN_TIMEOUT` | `120` (2 min) | Maximum execution time per individual turn before process group SIGKILL. | `120` to `180` seconds. |
| `SESSION_MAX_LIFETIME` | `86400` (24 hr) | Hard wall-clock lifetime cap before a session expires regardless of activity (clamped min `5s` for testing). | `43200` to `86400` seconds. |
| `DEFAULT_EFFORT` | `""` | Optional default reasoning effort (`low`, `med`, `high`) when requests omit `effort`. | `"low"` or `"med"`. |
| `MAX_ACTIVE_SESSIONS` | `10` | Hard cap on total concurrently warm subprocesses across all tenants. | Set based on host RAM (~150 MB per warm `bwrap` process). |
| `MAX_QUEUED_TURNS_PER_SESSION` | `3` | Maximum pending messages queued on a single session's FIFO lock. | `3` to `5` to prevent WhatsApp double-text buildup. |
| `ATTACHMENT_HOST_ALLOWLIST` | `""` | Comma-separated list of allowed domains for URL attachment fetching. | Set to trusted S3 / WhatsApp CDN hostnames. |
