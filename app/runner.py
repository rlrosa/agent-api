import asyncio
import json
import logging
import os
import shutil
import signal
import time
from typing import Any, Dict, List, Optional
from app.agents import (
    AGENTS,
    ensure_available,
    is_unknown_model_error,
    model_fallback_direction,
    next_fallback_model,
    record_model_fallback,
    strip_model_tier,
)
from app.claude_token import CLAUDE_TOKEN_ENV, claude_oauth_token, mask_token
from app.config import get_settings
from app.db import finish_job, get_job, set_job_effective_model

from app.ratelimit import is_rate_limit_error



logger = logging.getLogger("agent-api.runner")
ACTIVE_PROCESSES: Dict[str, asyncio.subprocess.Process] = {}

UNREADABLE_ATTACHMENT_PATTERNS = [
    "could not be found or read from disk",
    "could not be found or accessed on the disk",
    "file not found at specified",
    "attachment file missing",
    "receipt file not found",
    "audio perception failed and no file attached",
    "specified media attachment file",
    "specified image file could not be found",
]


def find_declared_attachments(prompt: str, workspace_path: str) -> List[str]:
    paths = []
    in_attached_section = False
    for line in prompt.splitlines():
        line_str = line.strip()
        if "Attached files (read them from disk as needed):" in line_str or "Attached files:" in line_str:
            in_attached_section = True
            continue
        if in_attached_section:
            if line_str.startswith("- "):
                raw_path = line_str[2:].strip()
                if raw_path.startswith("./"):
                    full_path = os.path.normpath(os.path.join(workspace_path, raw_path))
                else:
                    full_path = os.path.abspath(raw_path)
                paths.append(full_path)
            elif line_str and not line_str.startswith("-"):
                in_attached_section = False
    return paths




def _argv_model(argv: Optional[List[str]], agent_name: str) -> Optional[str]:
    """Return the model option from an unwrapped agent command."""
    value_options = {"--effort", "--add-dir", "--output-format", "--allowed-tools", "--permission-mode"}
    if agent_name == "agy":
        # Agy takes the prompt as a value; Claude's -p is a flag and reads stdin.
        value_options.add("-p")
    args = iter(argv[1:] if argv else ())
    for arg in args:
        if arg == "--":
            break
        if arg == "--model":
            return next(args, None)
        if arg in value_options:
            next(args, None)
    return None


def kill_active_job_process(job_id: str) -> bool:
    proc = ACTIVE_PROCESSES.get(job_id)
    if proc and proc.returncode is None:
        try:
            try:
                proc.kill()
            except Exception:
                pass
            pgid = os.getpgid(proc.pid)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except Exception:
                pass
            for pipe in (proc.stdout, proc.stderr, proc.stdin):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            return True
        except Exception:
            pass
    return False





def build_scrubbed_env(settings, agent: Optional[str] = None) -> Dict[str, str]:
    """The environment for an agent subprocess. Pass `agent`: only `claude` gets the Claude token."""
    allowed_keys = {"PATH", "HOME"}
    if settings.passthrough_env:
        for name in settings.passthrough_env.split(","):
            name = name.strip()
            if name:
                allowed_keys.add(name)

    scrubbed = {}
    for k, v in os.environ.items():
        if k in allowed_keys:
            scrubbed[k] = v

    if "PATH" not in scrubbed and "PATH" in os.environ:
        scrubbed["PATH"] = os.environ["PATH"]
    if "HOME" not in scrubbed and "HOME" in os.environ:
        scrubbed["HOME"] = os.environ["HOME"]

    # Force agy to use file-based token storage (~/.gemini/antigravity-cli/antigravity-oauth-token)
    # instead of probing D-Bus / gnome-keyring-daemon and migrating/deleting the file token.
    scrubbed.pop("DBUS_SESSION_BUS_ADDRESS", None)
    scrubbed["SSH_CONNECTION"] = "1"

    # The Claude token goes to claude and nobody else, even if PASSTHROUGH_ENV names it.
    scrubbed.pop(CLAUDE_TOKEN_ENV, None)
    token = claude_oauth_token()
    if agent == "claude" and token:
        scrubbed[CLAUDE_TOKEN_ENV] = token

    return scrubbed


def check_bwrap_confinement() -> Dict[str, Any]:
    settings = get_settings()
    if not settings.bwrap_enabled:
        return {"enabled": False, "available": False, "mode": "disabled"}

    bwrap_path = shutil.which("bwrap")
    if not bwrap_path:
        mode = "unconfined_warning" if settings.allow_unconfined else "enforced"
        return {"enabled": True, "available": False, "mode": mode}

    return {"enabled": True, "available": True, "mode": "enforced"}


def wrap_cmd_with_bwrap(cmd: List[str], workspace_path: str, agent: str) -> List[str]:
    settings = get_settings()
    if not settings.bwrap_enabled:
        return cmd

    bwrap_path = shutil.which("bwrap")
    if not bwrap_path:
        if not settings.allow_unconfined:
            raise RuntimeError("Confinement error: bubblewrap (bwrap) binary missing or unexecutable, refusing unconfined execution")
        logger.warning(f"UNCONFINED EXECUTION WARNING: bwrap missing/disabled, executing unconfined due to ALLOW_UNCONFINED=1 for agent '{agent}'")
        return cmd


    bwrap_cmd = [
        bwrap_path,
        "--die-with-parent",
        "--new-session",
        "--dir", "/etc",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/sbin", "/sbin",
        "--ro-bind", "/lib", "/lib",
    ]

    if os.path.exists("/lib64"):
        bwrap_cmd.extend(["--ro-bind", "/lib64", "/lib64"])

    for etc_item in ["resolv.conf", "ssl", "ca-certificates", "hosts", "nsswitch.conf", "gai.conf"]:
        path = os.path.join("/etc", etc_item)
        if os.path.exists(path):
            bwrap_cmd.extend(["--ro-bind", path, path])

    home_dir = os.environ.get("HOME") or os.path.expanduser("~")
    bwrap_cmd.extend([
        "--dev", "/dev",
        "--proc", "/proc",
        "--share-net",
        "--tmpfs", "/tmp",
        "--tmpfs", home_dir,
    ])
    local_dir = os.path.join(home_dir, ".local")
    if os.path.exists(local_dir):
        bwrap_cmd.extend(["--ro-bind", local_dir, local_dir])

    if agent == "agy":
        gemini_dir = os.path.join(home_dir, ".gemini")
        if os.path.exists(gemini_dir):
            bwrap_cmd.extend([
                "--ro-bind", gemini_dir, gemini_dir,
                "--tmpfs", os.path.join(gemini_dir, "antigravity-cli/brain"),
                "--tmpfs", os.path.join(gemini_dir, "antigravity-cli/conversations"),
                "--tmpfs", os.path.join(gemini_dir, "antigravity-cli/cache"),
                "--tmpfs", os.path.join(gemini_dir, "antigravity-cli/log"),
            ])
        antigravity_config = os.path.join(home_dir, ".config", "antigravity")
        if os.path.exists(antigravity_config):
            bwrap_cmd.extend([
                "--ro-bind", antigravity_config, antigravity_config,
            ])
    elif agent == "claude":
        claude_dir = os.path.join(home_dir, ".claude")
        bwrap_cmd.extend(["--tmpfs", claude_dir])
        cred_file = os.path.join(claude_dir, ".credentials.json")
        # With a token configured, claude never reads the host login, so the sandbox does not get it.
        if not claude_oauth_token() and os.path.exists(cred_file):
            bwrap_cmd.extend([
                "--ro-bind", cred_file, cred_file,
            ])
        settings_file = os.path.join(claude_dir, "settings.json")
        if os.path.exists(settings_file):
            bwrap_cmd.extend([
                "--ro-bind", settings_file, settings_file,
            ])
        claude_json = os.path.join(home_dir, ".claude.json")
        if os.path.exists(claude_json):
            bwrap_cmd.extend([
                "--ro-bind", claude_json, claude_json,
            ])
    elif settings.allow_mock_agent and agent in ("mock_agy_session", "mock_claude_session"):
        import sys
        mock_script = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures", "mock_stream_agent.py")
        )
        if os.path.exists(mock_script):
            bwrap_cmd.extend(["--ro-bind", mock_script, mock_script])
        venv_prefix = os.path.abspath(sys.prefix)
        if os.path.exists(venv_prefix) and not venv_prefix.startswith(("/usr/", "/bin/", "/lib/")):
            bwrap_cmd.extend(["--ro-bind", venv_prefix, venv_prefix])

    bwrap_cmd.extend([
        "--bind", workspace_path, workspace_path,
        "--chdir", workspace_path,
    ])
    bwrap_cmd.extend(cmd)
    return bwrap_cmd



async def run_job(
    job: Dict[str, Any],
    custom_argv: Optional[List[str]] = None,
    _fallback_from: Optional[str] = None,
    _deadline: Optional[float] = None,
) -> Dict[str, Any]:
    settings = get_settings()
    job_id = job["id"]
    agent_name = job["agent"]

    work_root = settings.work_root
    workspace_path = os.path.join(work_root, job_id)
    attachments_path = os.path.join(workspace_path, "attachments")

    os.makedirs(attachments_path, exist_ok=True)

    env = build_scrubbed_env(settings, agent_name)
    prompt = job["prompt"]
    raw_argv: Optional[List[str]] = None

    if custom_argv is not None:
        argv = wrap_cmd_with_bwrap(custom_argv, workspace_path, agent_name)
        stdin_bytes = None
    else:
        if job["agent"] == "mock_429":
            return finish_job(
                job_id,
                status="failed",
                exit_code=429,
                stderr="HTTP 429 Too Many Requests: Rate limit quota exceeded. Please try again later.",
                error="HTTP 429 Too Many Requests: Rate limit quota exceeded. Please try again later.",
            )
        ensure_available(agent_name)
        agent_data = AGENTS[agent_name]
        spec = agent_data["spec"]
        builder = agent_data["argv_builder"]

        raw_argv = builder(
            prompt,
            model=job.get("model"),
            effort=job.get("effort"),
            workspace_path=workspace_path,
        )

        try:
            argv = wrap_cmd_with_bwrap(raw_argv, workspace_path, agent_name)
        except RuntimeError as conf_err:
            logger.error(f"Job {job_id} confinement error: {conf_err}")
            return finish_job(
                job_id=job_id,
                status="failed",
                exit_code=-1,
                error=str(conf_err),
                db_path=job.get("db_path"),
            )



        if spec.prompt_delivery == "stdin":
            stdin_bytes = prompt.encode("utf-8")
        else:
            stdin_bytes = None

    # Pre-execution attachment guard (F2)
    declared_attachments = find_declared_attachments(prompt, workspace_path)
    for att_path in declared_attachments:
        if not os.path.exists(att_path):
            error_msg = f"Attachment file missing from workspace prior to execution: {att_path}"
            logger.error(f"Job {job_id} pre-execution guard failed: {error_msg}")
            return finish_job(
                job_id=job_id,
                status="failed",
                exit_code=-1,
                error=error_msg,
                db_path=job.get("db_path"),
            )

    timeout = job.get("timeout") or settings.job_timeout
    status = "failed"
    exit_code = None
    stdout_str = None
    stderr_str = None
    error_msg = None
    input_tokens = None
    output_tokens = None
    cached_tokens = None
    total_tokens = None
    cost_usd = None

    proc = None
    deadline = _deadline if _deadline is not None else time.monotonic() + float(timeout)
    try:
        if deadline <= time.monotonic():
            raise asyncio.TimeoutError
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=workspace_path,
            env=env,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        ACTIVE_PROCESSES[job_id] = proc
        if _fallback_from is not None:
            fallback_model = job["model"]
            direction = model_fallback_direction(agent_name, _fallback_from, fallback_model)
            logger.warning(
                f"MODEL_FALLBACK job={job_id} agent={agent_name} unavailable_model={_fallback_from} "
                f"fallback_model={fallback_model} direction={direction}: agent rejected the model; retrying once"
            )
            record_model_fallback(agent_name, _fallback_from, fallback_model)

        stdout_data, stderr_data = await asyncio.wait_for(
            proc.communicate(input=stdin_bytes),
            timeout=deadline - time.monotonic(),
        )

        # Mask before anything below stores, logs or returns the output.
        stdout_str = mask_token(stdout_data.decode("utf-8", errors="replace"))
        stderr_str = mask_token(stderr_data.decode("utf-8", errors="replace"))
        exit_code = proc.returncode


        if exit_code == 0:
            status = "completed"
            error_msg = None

            # Output validation guard (F3): detect missing/unreadable attachment output
            matched_pattern = None
            if stdout_str:
                stdout_lower = stdout_str.lower()
                for pat in UNREADABLE_ATTACHMENT_PATTERNS:
                    if pat in stdout_lower:
                        matched_pattern = pat
                        break

            if matched_pattern:
                status = "failed"
                exit_code = -1
                error_msg = f"Output validation guard failed: agent reported missing attachment ('{matched_pattern}')"
                logger.error(f"Job {job_id} output validation guard failed: {error_msg}")
            else:
                try:
                    parsed = json.loads(stdout_str)
                    if isinstance(parsed, dict):
                        if agent_name == "agy":
                            answer = parsed.get("response")
                            if answer is not None:
                                stdout_str = str(answer)
                            usage = parsed.get("usage") or {}
                            input_tokens = usage.get("input_tokens")
                            output_tokens = usage.get("output_tokens")
                            cached_tokens = usage.get("cache_read_tokens") or usage.get("cache_read_input_tokens")
                            total_tokens = usage.get("total_tokens") or (
                                (input_tokens or 0) + (output_tokens or 0)
                            )
                        elif agent_name == "claude":
                            answer = parsed.get("result")
                            if answer is not None:
                                stdout_str = str(answer)
                            usage = parsed.get("usage") or {}
                            input_tokens = usage.get("input_tokens")
                            output_tokens = usage.get("output_tokens")
                            cached_tokens = usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens")
                            total_tokens = (input_tokens or 0) + (output_tokens or 0)
                            if cached_tokens:
                                total_tokens += cached_tokens

                        # Cost resolution: upstream-reported cost wins over configured prices.
                        cost_usd = None
                        if agent_name == "claude" and parsed.get("total_cost_usd") is not None:
                            try:
                                cost_usd = float(parsed["total_cost_usd"])
                            except (ValueError, TypeError):
                                cost_usd = None

                        # Fallback to configured prices (in USD per 1M tokens) if upstream cost is absent
                        if cost_usd is None:
                            executed_model = _argv_model(raw_argv if custom_argv is None else custom_argv, agent_name)
                            if not executed_model and job.get("model"):
                                executed_model = job.get("model")

                            if executed_model and settings.model_prices:
                                m_key = executed_model.lower()
                                base_key = strip_model_tier(m_key)
                                price_val = settings.model_prices.get(m_key)
                                if price_val is None:
                                    price_val = settings.model_prices.get(base_key)

                                if price_val is not None:
                                    # All prices are in USD per 1M tokens
                                    if isinstance(price_val, dict):
                                        in_rate = float(price_val.get("input", 0.0))
                                        out_rate = float(price_val.get("output", 0.0))
                                        cost_usd = round(
                                            ((input_tokens or 0) * in_rate + (output_tokens or 0) * out_rate) / 1_000_000.0,
                                            6,
                                        )
                                    elif isinstance(price_val, (int, float)):
                                        # Bare scalar interpreted as USD per 1M total tokens
                                        cost_usd = round(
                                            (total_tokens or 0) * float(price_val) / 1_000_000.0,
                                            6,
                                        )

                    logger.info(
                        f"Job {job_id} parsed tokens for agent {agent_name}: input={input_tokens}, output={output_tokens}, "
                        f"total={total_tokens}, cost={cost_usd}, new_stdout_len={len(stdout_str)}"
                    )
                except Exception as parse_err:
                    logger.warning(f"Job {job_id} stdout JSON parse fallback: {parse_err}")

        else:
            status = "failed"
            error_msg = stderr_str.strip() if stderr_str.strip() else f"Process exited with exit code {exit_code}"

    except asyncio.TimeoutError:
        status = "failed"
        error_msg = f"Job timed out after {timeout}s"
        exit_code = -1

        if proc is not None:
            pid = proc.pid
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                pass
            try:
                proc.terminate()
            except Exception:
                pass

            await asyncio.sleep(0.2)

            try:
                os.killpg(pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                pass

            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass

    except Exception as exc:
        status = "failed"
        error_msg = mask_token(str(exc))
        exit_code = -1

    finally:
        ACTIVE_PROCESSES.pop(job_id, None)
        # Defer workspace deletion if job will be retried (F1)
        attempts = job.get("attempts", 1)
        max_attempts = settings.max_attempts
        is_rate_limit = is_rate_limit_error(
            stdout=stdout_str,
            stderr=stderr_str,
            error=error_msg,
            exit_code=exit_code,
        )
        will_retry = is_rate_limit and (attempts < max_attempts)

        # The agent's CLI no longer recognises the model: retry once on a sibling from its spec.models
        # (workspace must survive). The model asked of the CLI comes from argv, not job["model"]:
        # it is what was actually rejected (tier stripped when effort is set; absent if none was sent).
        failed_model = None
        fallback_model = None
        if (
            status == "failed"
            and custom_argv is None
            and exit_code not in (0, None)
            and _fallback_from is None
            and is_unknown_model_error(agent_name, stderr_str, error_msg)
        ):
            failed_model = _argv_model(raw_argv, agent_name)
            fallback_model = next_fallback_model(agent_name, failed_model) if failed_model else None
        if fallback_model:
            current = get_job(job_id, db_path=job.get("db_path"))
            if current and current.get("status") == "canceled":
                logger.info(f"Job {job_id} canceled; skipping model fallback to {fallback_model}")
                fallback_model = None
            elif deadline <= time.monotonic():
                logger.warning(f"Job {job_id} has no time budget left for model fallback to {fallback_model}")
                fallback_model = None

        should_keep = (settings.keep_workspace_on_failure and status == "failed") or will_retry or bool(fallback_model)
        if not should_keep:
            if os.path.exists(workspace_path):
                shutil.rmtree(workspace_path, ignore_errors=True)
            from app.attachments import get_upload_staging_dir
            shutil.rmtree(get_upload_staging_dir(workspace_path), ignore_errors=True)

    if fallback_model:
        # Keep the stored model and timeout; both attempts share one execution deadline.
        return await run_job(
            {**job, "model": fallback_model},
            _fallback_from=failed_model,
            _deadline=deadline,
        )

    if _fallback_from is not None and proc is not None:
        set_job_effective_model(job_id, job["model"], db_path=job.get("db_path"))

    result = finish_job(
        job_id=job_id,
        status=status,
        exit_code=exit_code,
        stdout=stdout_str,
        stderr=stderr_str,
        error=error_msg,
        finished_at=None,
        db_path=job.get("db_path"),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        total_tokens=total_tokens,
        cost_usd=cost_usd,
    )
    return result


def validate_distinct_work_roots(work_root: str, session_work_root: str) -> None:
    """Reject equal or nested WORK_ROOT and SESSION_WORK_ROOT so neither sweeper touches the other's tree."""
    real_jobs = os.path.realpath(os.path.abspath(work_root))
    real_sess = os.path.realpath(os.path.abspath(session_work_root))
    if real_jobs == real_sess:
        raise ValueError(f"WORK_ROOT and SESSION_WORK_ROOT must be distinct (both resolve to '{real_jobs}')")
    common = os.path.commonpath([real_jobs, real_sess])
    if common in (real_jobs, real_sess):
        raise ValueError(
            f"WORK_ROOT ('{real_jobs}') and SESSION_WORK_ROOT ('{real_sess}') must not be nested inside each other"
        )


def sweep_orphaned_workspaces(
    work_root: Optional[str] = None,
    db_path: Optional[str] = None,
    min_age_seconds: float = 300.0,
) -> int:
    settings = get_settings()
    root = work_root or settings.work_root
    validate_distinct_work_roots(root, settings.session_work_root)
    if not os.path.exists(root):
        return 0

    now = time.time()
    reaped = 0

    for item in os.listdir(root):
        if item == ".staging":
            staging_root = os.path.join(root, ".staging")
            if os.path.isdir(staging_root):
                for sub_item in os.listdir(staging_root):
                    sub_dir = os.path.join(staging_root, sub_item)
                    if not os.path.isdir(sub_dir):
                        continue
                    try:
                        if (now - os.path.getmtime(sub_dir)) < min_age_seconds:
                            continue
                    except OSError:
                        continue
                    sub_job = get_job(sub_item, db_path=db_path)
                    if sub_job is None or sub_job.get("status") in ("completed", "failed", "canceled"):
                        shutil.rmtree(sub_dir, ignore_errors=True)
            continue
        job_dir = os.path.join(root, item)
        if not os.path.isdir(job_dir):
            continue

        try:
            mtime = os.path.getmtime(job_dir)
        except OSError:
            continue

        if (now - mtime) < min_age_seconds:
            continue

        job = get_job(item, db_path=db_path)
        if job is None or job.get("status") in ("completed", "failed", "canceled"):
            try:
                shutil.rmtree(job_dir, ignore_errors=True)
                reaped += 1
            except Exception as err:
                logger.warning(f"Failed to sweep orphaned workspace {job_dir}: {err}")

    return reaped

