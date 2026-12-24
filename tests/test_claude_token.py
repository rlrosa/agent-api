"""CLAUDE_CODE_OAUTH_TOKEN: only `claude` gets it, nothing ever shows it, and without it nothing changes.

The token here is made up. Fake `claude` and `agy` executables stand in for the real CLIs: they print
the token on purpose, and its hash, so a test can tell "masked" from "never received"."""

import hashlib
import json
import logging
import os
import shutil
import stat
import textwrap
import time

import pytest
from fastapi.testclient import TestClient

from app.claude_token import TOKEN_MASK, TokenMaskStream, mask_token
from app.config import get_settings
from app.db import init_db
from app.main import app
from app.runner import build_scrubbed_env, wrap_cmd_with_bwrap
from app.security import rate_limiter

TOKEN = "sk-ant-oat01-MADEUP_for-tests-only-0123456789abcdefABCDEF"
TOKEN_SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
NO_TOKEN_SHA = hashlib.sha256(b"").hexdigest()
H = {"X-API-Key": "key-alice"}

FAKE_CLI = textwrap.dedent('''\
    #!/usr/bin/env python3
    import hashlib, json, os, sys, time
    name = os.path.basename(sys.argv[0])
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    report = json.dumps({
        "agent": name, "sha": hashlib.sha256(token.encode()).hexdigest(), "argv_has_token": bool(token) and token in " ".join(sys.argv),
        "host_login_visible": os.path.exists(os.path.expanduser("~/.claude/.credentials.json")),
        "env": sorted(k for k in os.environ if k not in ("PWD", "SHLVL", "_", "LC_CTYPE")),
    }) + "|" + token

    def emit(obj):
        print(json.dumps(obj), flush=True)

    if "stream-json" not in sys.argv:
        prompt = sys.stdin.read() if name == "claude" else sys.argv[2]
        if "FAIL" in prompt:
            print("bad credential " + token, file=sys.stderr)
            sys.exit(1)
        emit({"result": report} if name == "claude" else {"response": report, "status": "SUCCESS"})
        sys.exit(0)
    def delta(text):
        emit({"type": "stream_event", "parent_tool_use_id": None,
              "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}})

    for line in sys.stdin:
        if "TAIL" in line:
            delta("yes")
            emit({"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "id": "t1", "name": "Read"}}})
            delta("files")
            if "THEN_DIE" in line:
                sys.exit(1)
            emit({"type": "result", "subtype": "success", "result": "yesfiles", "usage": {}})
            continue
        if "DIE" in line:
            for part in (token[:20], token[20:] + " oauth token has expired"):
                print(part, end="", file=sys.stderr, flush=True)
                time.sleep(0.2)  # two separate reads for the service
            sys.exit(1)
        if "FAIL" in line:
            emit({"type": "result", "subtype": "error", "is_error": True, "error": "bad credential " + token, "result": ""})
            continue
        cut = len(report) - len(token) // 2
        for part in (report[:cut], report[cut:]):
            delta(part)
        emit({"type": "result", "subtype": "success", "result": report, "usage": {}})
    ''')


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A home with a stored claude login, fake CLIs on PATH, and a service on a temporary database."""
    rate_limiter.history.clear()
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text('{"made": "up"}')
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("claude", "agy"):
        cli = bin_dir / name
        cli.write_text(FAKE_CLI)
        cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    for name, value in {"DB_PATH": "data/jobs.db", "WORK_ROOT": "jobs", "SESSION_WORK_ROOT": "sessions"}.items():
        monkeypatch.setenv(name, str(tmp_path / value))
    monkeypatch.setenv("API_KEYS", "alice:key-alice:jobs+stats")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.delenv("LOG_EVENTS_DB", raising=False)
    monkeypatch.delenv("PASSTHROUGH_ENV", raising=False)
    (tmp_path / "data").mkdir()
    init_db(str(tmp_path / "data" / "jobs.db"))
    return tmp_path


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    # Listing it in PASSTHROUGH_ENV must not hand it to other agents.
    monkeypatch.setenv("PASSTHROUGH_ENV", "CLAUDE_CODE_OAUTH_TOKEN")


needs_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="bwrap not installed")


def _client():
    return TestClient(app, client=("127.0.0.1", 50000))


def _job(client, agent, prompt="hello"):
    r = client.post("/v1/jobs", headers=H, json={"agent": agent, "prompt": prompt, "wait": 30})
    assert r.status_code in (200, 201, 202), r.text
    deadline = time.time() + 30
    job = r.json()
    while job["status"] in ("pending", "running") and time.time() < deadline:
        time.sleep(0.1)
        job = client.get(f"/v1/jobs/{job['id']}", headers=H).json()
    return job


def _report(text):
    body, _, printed = text.rpartition("|")
    return json.loads(body), printed


def _assert_token_nowhere(host_dir, *texts):
    """Not in the given responses, and not in any byte the service wrote (job, session and event databases)."""
    for text in texts:
        assert TOKEN not in text
    deadline = time.time() + 5
    while True:  # until SQLite has folded its -wal/-shm files into the databases
        files = [os.path.join(d, f) for d, _, names in os.walk(host_dir) for f in names]
        if not any(f.endswith(("-wal", "-shm")) for f in files) or time.time() > deadline:
            break
        time.sleep(0.05)
    assert any(f.endswith("jobs.db") for f in files) and any(f.endswith("events.db") for f in files)
    for path in files:
        with open(path, "rb") as fh:
            assert TOKEN.encode() not in fh.read(), path


# --- who gets it ------------------------------------------------------------------------------------

@pytest.mark.parametrize("agent", ["agy", "codex", "mock_claude_session", "mock_agy_session", None])
def test_only_claude_gets_the_token_even_when_passthrough_names_it(token, agent):
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in build_scrubbed_env(get_settings(), agent)
    assert build_scrubbed_env(get_settings(), "claude")["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN


@needs_bwrap
def test_token_replaces_the_host_login_in_the_claude_sandbox_and_stays_off_the_command_line(host, token):
    claude = wrap_cmd_with_bwrap(["claude"], str(host), "claude")
    assert not any(".credentials.json" in arg for arg in claude)
    for agent in ("claude", "agy"):
        assert TOKEN not in " ".join(wrap_cmd_with_bwrap([agent], str(host), agent))


@needs_bwrap
def test_claude_job_gets_the_token_and_agy_job_does_not_and_no_output_shows_it(host, token, caplog):
    caplog.set_level(logging.DEBUG)
    with _client() as client:
        claude, agy = _job(client, "claude"), _job(client, "agy")
        failed = _job(client, "claude", "FAIL")
        pages = [client.get(p, headers=H).text for p in
                 ("/v1/jobs", "/v1/logs", "/v1/stats/errors", "/v1/stats/summary", "/healthz", "/dashboard")]

    seen, printed = _report(claude["stdout"])
    assert seen["sha"] == TOKEN_SHA and printed == TOKEN_MASK
    assert not seen["argv_has_token"] and not seen["host_login_visible"]

    seen, printed = _report(agy["stdout"])
    assert seen["agent"] == "agy" and seen["sha"] == NO_TOKEN_SHA and printed == ""
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen["env"]

    assert failed["status"] == "failed"
    assert failed["error"] == failed["stderr"].strip() == f"bad credential {TOKEN_MASK}"
    _assert_token_nowhere(host, json.dumps([claude, agy, failed]), caplog.text, *pages)


@needs_bwrap
def test_claude_session_gets_the_token_and_no_turn_shows_it(host, token, caplog):
    caplog.set_level(logging.DEBUG)
    with _client() as client:
        def session():
            r = client.post("/v1/sessions", headers=H, json={"agent": "claude"})
            assert r.status_code == 201, r.text
            return f"/v1/sessions/{r.json()['id']}"

        url = session()
        plain = client.post(f"{url}/messages", headers=H, json={"prompt": "hi"})
        streamed = client.post(f"{url}/messages?stream=true", headers=H, json={"prompt": "hi"})
        failed = client.post(f"{url}/messages", headers=H, json={"prompt": "FAIL"})
        dying = session()
        died = client.post(f"{dying}/messages", headers=H, json={"prompt": "DIE"})
        after = [client.get(u, headers=H).text for u in (url, dying, "/v1/sessions", "/v1/logs")]

    seen, printed = _report(plain.json()["latest_turn"]["response"])
    assert seen["sha"] == TOKEN_SHA and printed == TOKEN_MASK and not seen["host_login_visible"]

    # The fake CLI cuts the token in two across text deltas: neither half may get out.
    deltas = "".join(json.loads(line[len("data: "):]).get("text", "")
                     for line in streamed.text.splitlines() if line.startswith("data: "))
    assert _report(deltas) == (seen, TOKEN_MASK)
    assert TOKEN[:20] not in streamed.text and TOKEN[-20:] not in streamed.text

    assert failed.status_code == 500 and TOKEN_MASK in failed.json()["detail"]
    # The dying CLI writes the token to stderr in two halves.
    assert died.status_code == 503 and TOKEN_MASK in died.json()["detail"]
    _assert_token_nowhere(host, plain.text, streamed.text, failed.text, died.text, caplog.text, *after)


@needs_bwrap
@pytest.mark.parametrize("prompt, last", [("TAIL", "result"), ("TAIL THEN_DIE", "error")])
def test_streamed_text_that_ends_like_a_token_start_is_complete_and_in_order(host, token, prompt, last):
    with _client() as client:
        sid = client.post("/v1/sessions", headers=H, json={"agent": "claude"}).json()["id"]
        body = client.post(f"/v1/sessions/{sid}/messages?stream=true", headers=H, json={"prompt": prompt}).text
    events, name = [], None
    for line in body.splitlines():
        if line.startswith("event: "):
            name = line[len("event: "):]
        elif line.startswith("data: "):
            events.append((name, json.loads(line[len("data: "):]).get("text", "")))
    kinds = [n for n, _ in events]
    step = kinds.index("step")
    assert "".join(t for n, t in events[:step] if n == "text_delta") == "yes"
    assert "".join(t for n, t in events[step:] if n == "text_delta") == "files"
    assert kinds[-1] == last


@needs_bwrap
def test_an_error_while_starting_claude_is_masked(host, token, monkeypatch):
    async def broken_spawn(*args, env, **kwargs):
        raise OSError(f"cannot start with {env['CLAUDE_CODE_OAUTH_TOKEN']}")
    with _client() as client:
        monkeypatch.setattr("app.runner.asyncio.create_subprocess_exec", broken_spawn)
        job = _job(client, "claude")
    assert job["status"] == "failed" and job["error"] == f"cannot start with {TOKEN_MASK}"


# --- without a token, everything is as before ---------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "  "])
def test_without_a_token_environment_sandbox_and_output_are_unchanged(host, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", value)
    base = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "SSH_CONNECTION": "1"}
    for agent in ("claude", "agy", None):
        assert build_scrubbed_env(get_settings(), agent) == base

    login = str(host / "home" / ".claude" / ".credentials.json")
    if shutil.which("bwrap"):
        argv = wrap_cmd_with_bwrap(["claude"], str(host), "claude")
        assert argv[argv.index(login) - 1:argv.index(login) + 2] == ["--ro-bind", login, login]

    text = f"sk-ant-oat01- {TOKEN} s"
    assert mask_token(text) == text
    stream = TokenMaskStream()
    assert [stream.feed("s"), stream.feed("sk-ant-"), stream.flush()] == ["s", "sk-ant-", ""]


@needs_bwrap
def test_without_a_token_jobs_and_sessions_use_the_host_login(host):
    with _client() as client:
        job = _job(client, "claude")
        sid = client.post("/v1/sessions", headers=H, json={"agent": "claude"}).json()["id"]
        turn = client.post(f"/v1/sessions/{sid}/messages", headers=H, json={"prompt": "hi"}).json()
    for text in (job["stdout"], turn["latest_turn"]["response"]):
        seen, printed = _report(text)
        assert seen["host_login_visible"] and seen["sha"] == NO_TOKEN_SHA and printed == ""
        assert seen["env"] == ["HOME", "PATH", "SSH_CONNECTION"]


# --- masking text that arrives in pieces ----------------------------------------------------------------

@pytest.mark.parametrize("size", [1, 2, 7, 30, len(TOKEN), 500])
def test_token_split_at_any_size_is_masked_and_other_text_is_complete(token, size):
    text = f"sk-ant is a prefix; {TOKEN}{TOKEN} and {TOKEN[:-1]}! ends with sk-"
    stream = TokenMaskStream()
    pieces = [stream.feed(text[i:i + size]) for i in range(0, len(text), size)] + [stream.flush()]
    assert "".join(pieces) == text.replace(TOKEN, TOKEN_MASK)


@pytest.mark.parametrize("cut", [17, 30, len(TOKEN) - 1])
def test_a_token_cut_off_midway_is_masked(token, cut):
    stream = TokenMaskStream()
    assert stream.feed("key: " + TOKEN[:cut]) + stream.flush() == f"key: {TOKEN_MASK}"
