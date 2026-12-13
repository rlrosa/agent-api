"""SSE progress streaming for session turns: POST /v1/sessions/{id}/messages?stream=true."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app
from app.security import rate_limiter
from app.sessions import (
    TurnEventSink,
    _forward_progress,
    agy_progress_events,
    claude_progress_events,
)

AGENTS = ["mock_agy_session", "mock_claude_session"]


@pytest.fixture
def server_env(tmp_path, monkeypatch):
    rate_limiter.history.clear()
    test_db = str(tmp_path / "test_streaming.db")
    for sub in ("sessions_work", "jobs_work"):
        os.makedirs(tmp_path / sub, exist_ok=True)
    monkeypatch.setenv("DB_PATH", test_db)
    monkeypatch.setenv("SESSION_WORK_ROOT", str(tmp_path / "sessions_work"))
    monkeypatch.setenv("WORK_ROOT", str(tmp_path / "jobs_work"))
    monkeypatch.setenv("API_KEY", "test-secret-key")
    monkeypatch.setenv("API_KEYS", "alice:key-alice:jobs,bob:key-bob:jobs")
    monkeypatch.setenv("ALLOW_MOCK_AGENT", "1")
    monkeypatch.setenv("BWRAP_ENABLED", "0")
    init_db(test_db)


@pytest.fixture
def http_client(server_env):
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        yield client


H = {"X-API-Key": "key-alice"}


def _spawn(client, agent):
    r = client.post("/v1/sessions", headers=H, json={"agent": agent})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _parse_sse(lines):
    """Yield (event, data) pairs; comment frames come back as ('#', text)."""
    event, data = None, []
    for line in lines:
        if line == "":
            if event is not None:
                yield event, json.loads("\n".join(data))
            event, data = None, []
        elif line.startswith(":"):
            yield "#", line[1:].strip()
        elif line.startswith("event: "):
            event = line[len("event: "):]
        elif line.startswith("data: "):
            data.append(line[len("data: "):])


def _stream(client, session_id, prompt):
    with client.stream("POST", f"/v1/sessions/{session_id}/messages?stream=true", headers=H, json={"prompt": prompt}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        return list(_parse_sse(r.iter_lines()))


# ------------------------------------------------------------------------------
# Driver event mapping
# ------------------------------------------------------------------------------


def test_agy_step_updates_map_to_text_deltas_and_tool_steps():
    def su(**kw):
        return {"event": "step_update", "step_update": kw}

    assert agy_progress_events(su(step_type="agent_response", state="ACTIVE", text_delta="Hi")) == [
        {"type": "text_delta", "text": "Hi"}
    ]
    assert agy_progress_events(su(step_type="tool", state="ACTIVE", step_index=2, tool_name="run_command")) == [
        {"type": "step", "kind": "tool", "state": "started", "id": "2", "name": "run_command"}
    ]
    assert agy_progress_events(su(step_type="tool", state="ERROR", step_index=2))[0]["state"] == "error"
    assert agy_progress_events(su(step_type="tool", state="DONE", step_index=2))[0]["state"] == "done"
    # Ignored: user echo, empty delta, unknown state, legacy non-dict payloads.
    assert agy_progress_events(su(step_type="user_input", state="DONE")) == []
    assert agy_progress_events(su(step_type="agent_response", state="DONE", text_delta="")) == []
    assert agy_progress_events(su(step_type="tool", state="PENDING")) == []
    assert agy_progress_events({"event": "step_update", "step": 1}) == []


def test_agy_progress_mapping_ignores_unhashable_or_odd_fields():
    def su(**kw):
        return {"event": "step_update", "step_update": kw}

    assert agy_progress_events(su(step_type="tool", state=["x"])) == []
    assert agy_progress_events(su(step_type="tool", state={"a": 1})) == []
    assert agy_progress_events(su(step_type=["x"], state="DONE")) == []


def test_a_mapper_that_raises_is_skipped_with_one_log_line(caplog):
    got = []

    def broken_mapper(_evt):
        raise TypeError("cannot use 'list' as a dict key")

    with caplog.at_level("WARNING", logger="agent-api.sessions"):
        _forward_progress(got.append, broken_mapper, {"event": "step_update"})
        _forward_progress(got.append, lambda _e: [{"type": "text_delta", "text": "ok"}], {})
    assert got == [{"type": "text_delta", "text": "ok"}]
    warnings = [r for r in caplog.records if "Unreadable progress event skipped" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].exc_info is None

    # No subscriber (the plain path): the mapper is never called.
    _forward_progress(None, broken_mapper, {})


def test_claude_stream_events_map_to_text_deltas_and_tool_steps():
    names = {}

    def se(inner, parent=None):
        return {"type": "stream_event", "event": inner, "parent_tool_use_id": parent}

    text = se({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}})
    assert claude_progress_events(text, names) == [{"type": "text_delta", "text": "Hi"}]

    start = se({"type": "content_block_start", "content_block": {"type": "tool_use", "id": "t1", "name": "Read"}})
    assert claude_progress_events(start, names) == [
        {"type": "step", "kind": "tool", "state": "started", "id": "t1", "name": "Read"}
    ]
    result = {
        "type": "user",
        "parent_tool_use_id": None,
        "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True}]},
    }
    assert claude_progress_events(result, names) == [
        {"type": "step", "kind": "tool", "state": "error", "id": "t1", "name": "Read"}
    ]
    assert names == {}

    # Ignored: sub-agent output, thinking and tool-input deltas, plain user text.
    assert claude_progress_events(se(text["event"], parent="toolu_x"), names) == []
    assert claude_progress_events(se({"type": "content_block_delta", "delta": {"type": "thinking_delta"}}), names) == []
    assert claude_progress_events(se({"type": "content_block_delta", "delta": {"type": "input_json_delta"}}), names) == []
    assert claude_progress_events({"type": "user", "message": {"content": "hi"}}, names) == []


def test_sink_drops_past_its_bound_reports_the_gap_and_ignores_events_once_closed():
    sink = TurnEventSink(max_pending=2)
    for i in range(5):
        sink.emit({"type": "text_delta", "text": str(i)})
    sink.finish()
    items = [sink.queue.get_nowait() for _ in range(sink.queue.qsize())]
    assert items[:2] == [{"type": "text_delta", "text": "0"}, {"type": "text_delta", "text": "1"}]
    assert items[2] == {"type": "gap", "dropped": 3}
    assert TurnEventSink.is_done(items[3])

    sink.close()
    sink.emit({"type": "text_delta", "text": "late"})
    sink.finish()
    assert sink.queue.empty()


# ------------------------------------------------------------------------------
# HTTP
# ------------------------------------------------------------------------------


@pytest.mark.parametrize("agent", AGENTS)
def test_streamed_turn_forwards_progress_then_the_same_envelope_as_the_plain_response(http_client, agent):
    sid = _spawn(http_client, agent)
    events = [e for e in _stream(http_client, sid, "Streamed TOOL_STEP") if e[0] != "#"]
    names = [e[0] for e in events]

    assert names[0] == "turn"
    assert events[0][1]["session_id"] == sid and events[0][1]["turn_index"] == 0
    assert names[1] == "status" and events[1][1] == {"state": "running"}
    steps = [d for n, d in events if n == "step"]
    assert [s["state"] for s in steps] == ["started", "done"]
    assert all(s["kind"] == "tool" and s.get("name") for s in steps)
    assert names[-1] == "result"

    result = events[-1][1]
    streamed_text = "".join(d["text"] for n, d in events if n == "text_delta")
    assert streamed_text == result["latest_turn"]["response"] == "Echo [turn 1]: Streamed TOOL_STEP"
    assert "SUBAGENT" not in streamed_text
    assert result["turn_count"] == 1 and result["status"] == "idle"
    assert result["expires_at"] is not None

    # The plain path returns the identical envelope shape, as JSON.
    plain = http_client.post(f"/v1/sessions/{sid}/messages", headers=H, json={"prompt": "Plain"})
    assert plain.status_code == 200
    assert plain.headers["content-type"].startswith("application/json")
    assert set(plain.json()) == set(result)
    assert plain.json()["latest_turn"]["response"] == "Echo [turn 2]: Plain"


@pytest.mark.parametrize("agent", AGENTS)
def test_malformed_progress_lines_never_fail_a_streamed_turn(http_client, agent):
    sid = _spawn(http_client, agent)
    events = [e for e in _stream(http_client, sid, "MALFORMED_PROGRESS here") if e[0] != "#"]
    assert events[-1][0] == "result", events[-1]
    assert events[-1][1]["latest_turn"]["response"] == "Echo [turn 1]: MALFORMED_PROGRESS here"
    # Malformed fields are dropped, never passed through (claude still reports that a tool ran).
    for step in (d for n, d in events if n == "step"):
        assert isinstance(step.get("id", ""), str) and isinstance(step.get("name", ""), str)


@pytest.mark.parametrize("agent", AGENTS)
def test_streamed_turn_failure_ends_with_an_error_event(http_client, agent):
    sid = _spawn(http_client, agent)
    events = _stream(http_client, sid, "SOFT_ERROR please")
    assert events[-1][0] == "error"
    assert events[-1][1]["status_code"] == 500
    assert "Transient tool execution failure" in events[-1][1]["detail"]


def test_stream_request_rejected_before_admission_is_a_plain_http_error(http_client):
    r = http_client.post("/v1/sessions/does-not-exist/messages?stream=true", headers=H, json={"prompt": "x"})
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")


@pytest.fixture
def live_server(server_env):
    """A real uvicorn socket on the same app, so a client can genuinely hang up mid-stream
    (TestClient drains the whole body before it lets go)."""
    import socket
    import threading

    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.mark.parametrize("agent", AGENTS)
def test_client_disconnect_mid_turn_does_not_kill_the_turn(live_server, agent):
    import httpx

    prompt = "SLOW_STREAM:1.5:disconnect"
    with httpx.Client(base_url=live_server, headers=H, timeout=10) as client:
        r = client.post("/v1/sessions", json={"agent": agent})
        assert r.status_code == 201, r.text
        sid = r.json()["id"]

        with client.stream("POST", f"/v1/sessions/{sid}/messages?stream=true", json={"prompt": prompt}) as r:
            assert r.status_code == 200
            for name, _ in _parse_sse(r.iter_lines()):
                if name == "text_delta":
                    break  # hang up after the first delta, mid-turn
        # The reader is gone while the turn is still running.
        assert client.get(f"/v1/sessions/{sid}").json()["status"] == "busy"

        deadline = time.time() + 10
        turn = None
        while time.time() < deadline:
            d = client.get(f"/v1/sessions/{sid}?include_turns=true").json()
            if d["turns"] and d["turns"][0]["status"] != "running":
                turn = d["turns"][0]
                break
            time.sleep(0.1)
        assert turn is not None, "turn never finished after the client disconnected"
        assert turn["status"] == "completed"
        assert turn["response"] == f"Echo [turn 1]: {prompt}"
        assert d["status"] == "idle" and d["turn_count"] == 1

        # The session keeps working.
        nxt = client.post(f"/v1/sessions/{sid}/messages", json={"prompt": "after"})
        assert nxt.status_code == 200
        assert nxt.json()["turn_count"] == 2
        client.delete(f"/v1/sessions/{sid}")
