import asyncio
import json
import os
import shutil

import time
import pytest
from app.config import get_settings
from app.db import create_job, claim_next_job, init_db, get_job, cancel_job, schedule_retry
from app.runner import run_job, build_scrubbed_env
from app.attachments import compose_prompt


@pytest.fixture
def tmp_env(tmp_path):
    db_file = str(tmp_path / "runner_test.db")
    work_dir = str(tmp_path / "jobs")
    os.environ["API_KEY"] = "test-secret-key-123"
    os.environ["CANARY_SECRET"] = "do-not-leak-this-secret"
    os.environ["DB_PATH"] = db_file
    os.environ["WORK_ROOT"] = work_dir
    os.environ["JOB_TIMEOUT"] = "120"
    init_db(db_file)
    return {"db_path": db_file, "work_root": work_dir}


@pytest.mark.asyncio
async def test_run_job_mock_success(tmp_env):
    job = create_job("agy", "Reply with hello", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    custom_argv = ["python3", "-c", "print('hello from runner')"]
    result = await run_job(claimed, custom_argv=custom_argv)

    assert result["status"] == "completed"
    assert result["exit_code"] == 0
    assert "hello from runner" in result["stdout"]
    assert not os.path.exists(os.path.join(tmp_env["work_root"], job["id"]))


@pytest.mark.asyncio
async def test_env_scrubbing(tmp_env):
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/run/user/1000/bus"
    os.environ["PASSTHROUGH_ENV"] = "DBUS_SESSION_BUS_ADDRESS"
    try:
        job = create_job("agy", "Print env", db_path=tmp_env["db_path"])
        claimed = claim_next_job(db_path=tmp_env["db_path"])

        custom_argv = [
            "python3",
            "-c",
            "import os; [print(f'{k}={v}') for k, v in os.environ.items()]",
        ]
        result = await run_job(claimed, custom_argv=custom_argv)

        assert result["status"] == "completed"
        env_dump = result["stdout"]

        assert "API_KEY" not in env_dump
        assert "CANARY_SECRET" not in env_dump
        assert "DBUS_SESSION_BUS_ADDRESS" not in env_dump
        assert "PATH=" in env_dump
        assert "SSH_CONNECTION=1" in env_dump
    finally:
        os.environ.pop("PASSTHROUGH_ENV", None)


@pytest.mark.asyncio
async def test_nonzero_exit_outcome(tmp_env):
    job = create_job("agy", "Failing job", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    custom_argv = [
        "python3",
        "-c",
        "import sys; sys.stderr.write('fatal error occurred\\n'); sys.exit(42)",
    ]
    result = await run_job(claimed, custom_argv=custom_argv)

    assert result["status"] == "failed"
    assert result["exit_code"] == 42
    assert result["error"] == "fatal error occurred"
    assert result["status"] != "completed"


@pytest.mark.asyncio
async def test_timeout_and_pgroup_kill(tmp_env):
    job = create_job("agy", "Sleep job", timeout=2, db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    # Spawns a background child process that sleeps
    script = (
        "import subprocess, sys, time; "
        "subprocess.Popen(['sleep', '100']); "
        "time.sleep(100)"
    )
    custom_argv = ["python3", "-c", script]

    result = await run_job(claimed, custom_argv=custom_argv)

    assert result["status"] == "failed"
    assert result["exit_code"] == -1
    assert "timed out after 2s" in result["error"]
    assert not os.path.exists(os.path.join(tmp_env["work_root"], job["id"]))


@pytest.mark.asyncio
async def test_keep_workspace_on_failure(tmp_env):
    os.environ["KEEP_WORKSPACE_ON_FAILURE"] = "1"
    try:
        job = create_job("agy", "Failing job keep ws", db_path=tmp_env["db_path"])
        claimed = claim_next_job(db_path=tmp_env["db_path"])

        custom_argv = ["python3", "-c", "import sys; sys.exit(1)"]
        result = await run_job(claimed, custom_argv=custom_argv)

        assert result["status"] == "failed"
        ws_path = os.path.join(tmp_env["work_root"], job["id"])
        assert os.path.exists(ws_path)
    finally:
        os.environ["KEEP_WORKSPACE_ON_FAILURE"] = "0"


@pytest.mark.asyncio
async def test_workspace_survives_retry(tmp_env):
    job = create_job("agy", "Analyze attached file", db_path=tmp_env["db_path"])
    job_id = job["id"]
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    ws_path = os.path.join(tmp_env["work_root"], job_id)
    att_dir = os.path.join(ws_path, "attachments")
    os.makedirs(att_dir, exist_ok=True)
    file_path = os.path.join(att_dir, "receipt.jpg")
    with open(file_path, "wb") as f:
        f.write(b"fake image bytes")

    prompt_with_att = compose_prompt("Analyze attached file", ["receipt.jpg"], workspace_path=ws_path)
    claimed["prompt"] = prompt_with_att

    # Rate-limited attempt 1
    custom_argv = ["python3", "-c", "import sys; sys.stderr.write('HTTP 429 Too Many Requests\\n'); sys.exit(429)"]
    result = await run_job(claimed, custom_argv=custom_argv)

    # Assert workspace and attachment file survive
    assert os.path.exists(file_path), "Attachment file must survive rate-limited retry"


@pytest.mark.asyncio
async def test_pre_execution_attachment_guard(tmp_env):
    job = create_job("agy", "Analyze attached file", db_path=tmp_env["db_path"])
    job_id = job["id"]
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    ws_path = os.path.join(tmp_env["work_root"], job_id)
    missing_file_path = os.path.join(ws_path, "attachments", "non_existent.jpg")

    prompt_with_missing_att = (
        "Analyze this\n\n"
        "Attached files (read them from disk as needed):\n"
        f"- {missing_file_path}"
    )
    claimed["prompt"] = prompt_with_missing_att

    custom_argv = ["python3", "-c", "print('this_should_not_run')"]
    result = await run_job(claimed, custom_argv=custom_argv)

    assert result["status"] == "failed"
    assert result["exit_code"] == -1
    assert "Attachment file missing from workspace prior to execution" in result["error"]
    assert missing_file_path in result["error"]
    assert "this_should_not_run" not in (result.get("stdout") or "")


@pytest.mark.asyncio
async def test_output_validation_guard(tmp_env):
    job = create_job("agy", "Parse receipt", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    unreadable_output = '{"is_receipt": false, "rejection_reason": "The specified media attachment file could not be found or read from disk."}'
    custom_argv = ["python3", "-c", f"print({json.dumps(unreadable_output)})"]
    result = await run_job(claimed, custom_argv=custom_argv)

    assert result["status"] == "failed"
    assert result["exit_code"] == -1
    assert "Output validation guard failed" in result["error"]
    assert "could not be found or read from disk" in result["error"]


@pytest.mark.asyncio
async def test_sweep_orphaned_workspaces(tmp_env):
    from app.runner import sweep_orphaned_workspaces
    from app.db import finish_job


    job1 = create_job("agy", "Completed job", db_path=tmp_env["db_path"])
    job1_id = job1["id"]
    claimed1 = claim_next_job(db_path=tmp_env["db_path"])
    finish_job(job1_id, status="completed", db_path=tmp_env["db_path"])

    ws1 = os.path.join(tmp_env["work_root"], job1_id)
    os.makedirs(ws1, exist_ok=True)
    old_time = time.time() - 600
    os.utime(ws1, (old_time, old_time))

    job2 = create_job("agy", "Retry job", db_path=tmp_env["db_path"])
    job2_id = job2["id"]
    claimed2 = claim_next_job(db_path=tmp_env["db_path"])
    finish_job(job2_id, status="pending_retry", db_path=tmp_env["db_path"])

    ws2 = os.path.join(tmp_env["work_root"], job2_id)
    os.makedirs(ws2, exist_ok=True)
    os.utime(ws2, (old_time, old_time))

    job3 = create_job("agy", "Recent job", db_path=tmp_env["db_path"])
    job3_id = job3["id"]
    claimed3 = claim_next_job(db_path=tmp_env["db_path"])
    finish_job(job3_id, status="completed", db_path=tmp_env["db_path"])

    ws3 = os.path.join(tmp_env["work_root"], job3_id)
    os.makedirs(ws3, exist_ok=True)

    reaped = sweep_orphaned_workspaces(
        work_root=tmp_env["work_root"],
        db_path=tmp_env["db_path"],
        min_age_seconds=300.0,
    )

    assert reaped == 1
    assert not os.path.exists(ws1), "Completed old workspace must be reaped"
    assert os.path.exists(ws2), "Pending retry workspace must be preserved"
    assert os.path.exists(ws3), "Recent workspace must be preserved"


def test_rate_limit_exit0_with_stderr_warning_is_not_rate_limited():
    from app.ratelimit import is_rate_limit_error

    # Case 1: Process succeeded (exit 0) with valid extraction JSON in stdout, but stderr has rate limit noise
    stdout_json = '{"is_receipt": true, "payee": "Test Payee S.R.L.", "amount": 4830, "currency": "$UY"}'
    stderr_warning = "HTTP 429: Too Many Requests encountered during subagent execution; retrying..."

    is_rl = is_rate_limit_error(
        stdout=stdout_json,
        stderr=stderr_warning,
        error=None,
        exit_code=0,
    )
    assert is_rl is False, "Exit code 0 with usable stdout MUST NOT be classified as rate-limited error"

    # Case 2: Process failed (exit 1) with rate limit noise in stderr -> SHOULD be classified as rate-limited
    is_rl_failed = is_rate_limit_error(
        stdout="",
        stderr=stderr_warning,
        error="Process exited with exit code 1",
        exit_code=1,
    )
    assert is_rl_failed is True, "Failed exit code with rate limit stderr MUST be classified as rate-limited error"


def test_av_italia_4429_ocr_address_is_not_rate_limited():
    from app.ratelimit import is_rate_limit_error

    # Alad Alfombras receipt containing street address "AV ITALIA 4429" inside stdout envelope
    stdout_alad_envelope = json.dumps({
        "status": "SUCCESS",
        "response": '{"is_receipt": true, "payee": "Alad Alfombras S.R.L.", "address": "AV ITALIA 4429", "amount": 4830, "currency": "$UY"}'
    })

    # Test Case A: Exit 0 run
    assert is_rate_limit_error(stdout=stdout_alad_envelope, stderr="", exit_code=0) is False

    # Test Case B: Non-zero exit code with SUCCESS envelope status
    assert is_rate_limit_error(stdout=stdout_alad_envelope, stderr="Warning notice", exit_code=1) is False


def test_price_429_in_response_payload_is_never_rate_limited():
    from app.ratelimit import is_rate_limit_error

    # Receipt with item price $ 429,00 or VERDULERIA 429 inside response payload
    stdout_price_429 = json.dumps({
        "status": "SUCCESS",
        "response": "TOTAL $ 429,00\nVERDULERIA 429"
    })

    # Test Case 1: Exit 0 run
    assert is_rate_limit_error(stdout=stdout_price_429, stderr="", exit_code=0) is False

    # Test Case 2: Exit 1 run (response payload must be excluded from pattern scanning)
    assert is_rate_limit_error(stdout=stdout_price_429, stderr="Warning: step took 4s", exit_code=1) is False


def test_genuine_rate_limit_is_detected():
    from app.ratelimit import is_rate_limit_error

    # Genuine rate limit in stderr
    assert is_rate_limit_error(stdout="", stderr="HTTP 429: Too Many Requests", exit_code=1) is True

    # Genuine rate limit in envelope error metadata
    stdout_err_envelope = json.dumps({
        "status": "ERROR",
        "error": "RESOURCE_EXHAUSTED: Rate limit exceeded for model"
    })
    assert is_rate_limit_error(stdout=stdout_err_envelope, stderr="", exit_code=1) is True


def test_unparseable_stdout_falls_back_safely():
    from app.ratelimit import is_rate_limit_error

    # Unparseable CLI crash output with non-rate-limit error
    assert is_rate_limit_error(stdout="Fatal crash: Segmentation fault (core dumped)", stderr="Process aborted", exit_code=139) is False

    # Unparseable CLI crash output with genuine rate limit in stderr
    assert is_rate_limit_error(stdout="Fatal crash: Segmentation fault", stderr="Error: 429 Too Many Requests", exit_code=1) is True

    # Choice (b) Assertion: stdout='not json 429', stderr='', exit_code=1 -> returns True
    assert is_rate_limit_error(stdout="not json 429", stderr="", exit_code=1) is True

    # Choice (b) Edge Case: stdout='not json 429', stderr='', exit_code=0 -> returns False (Layer 1 exit-0 success short-circuit)
    assert is_rate_limit_error(stdout="not json 429", stderr="", exit_code=0) is False

    # Choice (b) Edge Case: stdout='not json 4429', stderr='', exit_code=1 -> returns False (word-bounded 429 pattern)
    assert is_rate_limit_error(stdout="not json 4429", stderr="", exit_code=1) is False


@pytest.mark.asyncio
async def test_claude_upstream_cost_reporting(tmp_env):
    from app.db import create_job, claim_next_job, get_job

    job = create_job("claude", "Cost test", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])

    claude_json = json.dumps({
        "result": "Hello from Claude",
        "usage": {"input_tokens": 1200, "output_tokens": 300},
        "total_cost_usd": 0.0425,
    })
    custom_argv = ["python3", "-c", f"import sys; sys.stdout.write({json.dumps(claude_json)})"]
    result = await run_job(claimed, custom_argv=custom_argv)

    assert result["status"] == "completed"
    assert result["cost_usd"] == 0.0425

    # Check database persistence
    fetched = get_job(job["id"], db_path=tmp_env["db_path"])
    assert fetched["cost_usd"] == 0.0425










FAKE_AGY = (
    "import sys; m = sys.argv[-1]\n"
    "if m.startswith('gemini-4-hydrogen'):\n"
    "    sys.stderr.write('error: invalid model selection (--model \"%s\"): model %s is not recognized as a known model' % (m, m)); sys.exit(1)\n"
    "print('ran on ' + m)\n"
)


def _patch_fake_agy(monkeypatch, script=FAKE_AGY):
    import app.runner as runner
    from app.agents import resolve_model

    spec = runner.AGENTS["agy"]
    monkeypatch.setitem(
        runner.AGENTS,
        "agy",
        {**spec, "argv_builder": lambda prompt, model=None, effort=None, workspace_path=None: ["python3", "-c", script, "-p", prompt, "--model", resolve_model("agy", model)]},
    )
    monkeypatch.setattr(runner, "ensure_available", lambda name: None)
    monkeypatch.setenv("BWRAP_ENABLED", "0")
    monkeypatch.setattr("app.agents._MODEL_FALLBACKS", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["hi", "--model"])
async def test_unknown_model_falls_back_to_sibling(tmp_env, monkeypatch, caplog, prompt):
    from app.agents import get_model_fallbacks

    caplog.set_level("WARNING")
    _patch_fake_agy(monkeypatch)
    create_job("agy", prompt, model="gemini-4-hydrogen-low", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "completed"
    assert "ran on gemini-4-neon-low" in result["stdout"]
    row = get_job(claimed["id"], db_path=tmp_env["db_path"])
    assert row["model"] == "gemini-4-hydrogen-low"  # caller's intent is never overwritten
    assert row["effective_model"] == "gemini-4-neon-low"
    fb = get_model_fallbacks()["agy:gemini-4-hydrogen-low"]
    assert fb["to"] == "gemini-4-neon-low" and fb["count"] == 1 and fb["direction"] == "up"
    assert any("MODEL_FALLBACK" in r.message and "direction=up" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_unknown_model_fallback_is_single_hop(tmp_env, monkeypatch):
    # Every gemini model rejected: one retry only, then a plain failure (no loop, no cross-vendor jump).
    script = "import sys; m = sys.argv[-1]; sys.stderr.write('model %s is not recognized as a known model' % m); sys.exit(1)"
    _patch_fake_agy(monkeypatch, script)
    create_job("agy", "hi", model="gemini-4-hydrogen-low", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "failed"
    assert "gemini-4-neon-low" in result["stderr"]


@pytest.mark.asyncio
async def test_stdout_text_never_triggers_fallback(tmp_env, monkeypatch):
    # Agent output is data: the marker phrase in stdout of a failing job must not trigger a retry.
    script = "import sys; print('is not recognized as a known model'); sys.exit(1)"
    _patch_fake_agy(monkeypatch, script)
    create_job("agy", "hi", model="gemini-4-hydrogen-low", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "failed"
    row = get_job(claimed["id"], db_path=tmp_env["db_path"])
    assert row["model"] == "gemini-4-hydrogen-low"
    assert row["effective_model"] is None


@pytest.mark.asyncio
async def test_claude_unknown_model_falls_back_via_stderr_marker(tmp_env, monkeypatch):
    import app.runner as runner

    script = (
        "import sys; m = sys.argv[-1]\n"
        "if m in ('claude-sonnet-5', 'python3'):\n"
        "    print('There is an issue with the selected model'); sys.stderr.write('[claude-code:unrecognized_model]'); sys.exit(1)\n"
        "print('ran on ' + m)\n"
    )
    spec = runner.AGENTS["claude"]
    monkeypatch.setitem(
        runner.AGENTS,
        "claude",
        {**spec, "argv_builder": lambda prompt, model=None, effort=None, workspace_path=None: ["python3", "-c", script, "-p"] + (["--model", model] if model else [])},
    )
    monkeypatch.setattr(runner, "ensure_available", lambda name: None)
    monkeypatch.setenv("BWRAP_ENABLED", "0")
    create_job("claude", "hi", model="claude-sonnet-5", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "completed"
    assert "ran on claude-opus-4-8" in result["stdout"]


@pytest.mark.asyncio
async def test_fallback_keeps_null_model_intent_and_retry_reresolves(tmp_env, monkeypatch):
    from app.agents import get_model_fallbacks

    _patch_fake_agy(monkeypatch)
    create_job("agy", "hi", model=None, db_path=tmp_env["db_path"])  # default resolves to hydrogen-low, which the fake rejects
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)
    row = get_job(claimed["id"], db_path=tmp_env["db_path"])
    assert result["status"] == "completed"
    assert row["model"] is None
    assert row["effective_model"] == "gemini-4-neon-low"

    # A retry must start from the caller's intent again, not stay pinned to the fallback.
    schedule_retry(claimed["id"], time.time(), db_path=tmp_env["db_path"], reset_attempts=True)
    again = claim_next_job(db_path=tmp_env["db_path"])
    assert again["model"] is None
    assert again["effective_model"] is None
    await run_job(again)
    assert get_model_fallbacks()["agy:gemini-4-hydrogen-low"]["count"] == 2


@pytest.mark.asyncio
async def test_claude_without_requested_model_does_not_fall_back(tmp_env, monkeypatch):
    import app.runner as runner
    from app.agents import get_model_fallbacks

    monkeypatch.delenv("CLAUDE_DEFAULT_MODEL", raising=False)
    script = "import sys; sys.stderr.write('[claude-code:unrecognized_model]'); sys.exit(1)"
    spec = runner.AGENTS["claude"]
    monkeypatch.setitem(
        runner.AGENTS,
        "claude",
        {**spec, "argv_builder": lambda prompt, model=None, effort=None, workspace_path=None: ["python3", "-c", script]},
    )
    monkeypatch.setattr(runner, "ensure_available", lambda name: None)
    monkeypatch.setenv("BWRAP_ENABLED", "0")
    monkeypatch.setattr("app.agents._MODEL_FALLBACKS", {})
    create_job("claude", "hi", model=None, db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "failed"
    assert "[claude-code:unrecognized_model]" in result["stderr"]
    assert get_model_fallbacks() == {}
    assert get_job(claimed["id"], db_path=tmp_env["db_path"])["effective_model"] is None


@pytest.mark.asyncio
async def test_cancel_before_fallback_spawn_skips_fallback(tmp_env, monkeypatch):
    import app.runner as runner
    from app.agents import get_model_fallbacks

    _patch_fake_agy(monkeypatch)
    real = runner.is_unknown_model_error

    def cancel_then_detect(*args, **kwargs):
        cancel_job(claimed["id"], db_path=tmp_env["db_path"])
        return real(*args, **kwargs)

    monkeypatch.setattr(runner, "is_unknown_model_error", cancel_then_detect)
    create_job("agy", "hi", model="gemini-4-hydrogen-low", db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "canceled"
    assert "ran on gemini-4-neon" not in (result.get("stdout") or "")
    assert get_model_fallbacks() == {}
    assert get_job(claimed["id"], db_path=tmp_env["db_path"])["effective_model"] is None


@pytest.mark.asyncio
async def test_fallback_run_gets_remaining_timeout(tmp_env, monkeypatch):
    # First attempt burns 1.5s of a 3s budget; the fallback only gets what is left, so the 2.5s run times out.
    script = (
        "import sys, time; m = sys.argv[-1]\n"
        "if m.startswith('gemini-4-hydrogen'):\n"
        "    time.sleep(1.5); sys.stderr.write('model %s is not recognized as a known model' % m); sys.exit(1)\n"
        "time.sleep(2.5); print('ran on ' + m)\n"
    )
    _patch_fake_agy(monkeypatch, script)
    create_job("agy", "hi", model="gemini-4-hydrogen-low", timeout=3, db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    assert result["status"] == "failed"
    assert "timed out" in (result["error"] or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("setup_time", [2.5, 3.0])
async def test_fallback_setup_uses_original_deadline(tmp_env, monkeypatch, setup_time):
    from types import SimpleNamespace
    import app.runner as runner
    from app.agents import get_model_fallbacks

    _patch_fake_agy(monkeypatch)
    now = 100.0
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: now))
    wrap = runner.wrap_cmd_with_bwrap
    spawned = []
    timeouts = []
    spawn = asyncio.create_subprocess_exec
    wait_for = asyncio.wait_for

    def delayed_wrap(argv, *args):
        nonlocal now
        if argv[-1] == "gemini-4-neon-low":
            now += setup_time
        return wrap(argv, *args)

    async def track_spawn(*argv, **kwargs):
        spawned.append(argv[-1])
        return await spawn(*argv, **kwargs)

    async def track_timeout(awaitable, timeout):
        timeouts.append(timeout)
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(runner, "wrap_cmd_with_bwrap", delayed_wrap)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", track_spawn)
    monkeypatch.setattr(asyncio, "wait_for", track_timeout)
    create_job("agy", "hi", model="gemini-4-hydrogen-low", timeout=3, db_path=tmp_env["db_path"])
    claimed = claim_next_job(db_path=tmp_env["db_path"])
    result = await run_job(claimed)

    if setup_time < 3:
        assert spawned == ["gemini-4-hydrogen-low", "gemini-4-neon-low"]
        assert timeouts == [3, 0.5]
        assert result["status"] == "completed"
        assert result["effective_model"] == "gemini-4-neon-low"
    else:
        assert spawned == ["gemini-4-hydrogen-low"]
        assert timeouts == [3]
        assert result["status"] == "failed"
        assert "timed out after 3s" in result["error"]
        assert result["effective_model"] is None
        assert get_model_fallbacks() == {}
