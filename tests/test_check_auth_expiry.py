"""scripts/check-auth-expiry: the watchdog alerts before a claude login expires, and never reads
"could not check" as "fine"."""

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import textwrap

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "check-auth-expiry")
NOW = dt.datetime(2026, 12, 20, 12, 0, 0, tzinfo=dt.timezone.utc)
SECRET_FIELDS = {"email": "owner@example.com", "orgId": "org-secret-123", "orgName": "Secret Org"}


def _load():
    loader = importlib.machinery.SourceFileLoader("check_auth_expiry_mod", SCRIPT)
    spec = importlib.util.spec_from_loader("check_auth_expiry_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


mod = _load()


def _iso(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.123Z")


def _status(**overrides):
    payload = {"loggedIn": True, "authMethod": "claude.ai", **SECRET_FIELDS}
    payload.update(overrides)
    return payload


def _fake_claude(tmp_path, stdout: str, exit_code: int = 0, sleep_s: float = 0) -> str:
    """A stand-in `claude` that records its argv and env, then prints `stdout`."""
    path = tmp_path / "claude"
    path.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, sys, time
        with open({str(tmp_path / 'call.json')!r}, "w") as fh:
            json.dump({{"argv": sys.argv[1:], "env": dict(os.environ)}}, fh)
        time.sleep({sleep_s})
        sys.stdout.buffer.write({stdout!r}.encode("latin-1"))  # latin-1: lets a test send raw bytes
        sys.exit({exit_code})
        """))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _run_script(*args, env=None):
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True,
                          timeout=20, env=env)


# --- claude: the 72-hour threshold -------------------------------------------------------------

# `loginExpiresAt` is the latest end; the login can stop working 72 hours before it. So the 72 hours of
# warning start 144 hours before `loginExpiresAt`.
@pytest.mark.parametrize("hours_left, status", [
    (500, "ok"),
    (144.02, "ok"),
    (143.98, "expiring_soon"),
    (71, "expiring_soon"),  # may already have ended
    (2, "expiring_soon"),
    (0, "expired"),
    (-5, "expired"),
])
def test_claude_login_alerts_only_under_the_warning_window(hours_left, status):
    expires = NOW + dt.timedelta(hours=hours_left)
    r = mod.classify_claude_status(_status(loginExpiresAt=_iso(expires)), NOW, 72)
    assert r["status"] == status
    assert r["alert"] is (status != "ok")
    assert r["expires_at"] == expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    # _iso() adds the CLI's .123 milliseconds; seconds_remaining truncates toward zero.
    assert r["seconds_remaining"] == int((expires + dt.timedelta(milliseconds=123) - NOW).total_seconds())


def test_warning_window_is_configurable():
    expires = NOW + dt.timedelta(hours=172)
    payload = _status(loginExpiresAt=_iso(expires))
    assert mod.classify_claude_status(payload, NOW, 72)["status"] == "ok"
    assert mod.classify_claude_status(payload, NOW, 120)["status"] == "expiring_soon"


def test_expiring_alert_text_is_stable_between_runs_and_says_what_to_do():
    # The host watchdog deduplicates alerts on their text: a "time left" in it would re-send
    # the alert every 15 minutes for three days.
    expires = NOW + dt.timedelta(hours=72 + 41, minutes=5)
    payload = _status(loginExpiresAt=_iso(expires))
    first = mod.classify_claude_status(payload, NOW, 72)
    later = mod.classify_claude_status(payload, NOW + dt.timedelta(hours=20, minutes=15), 72)
    assert first["status"] == later["status"] == "expiring_soon"
    assert first["detail"] == later["detail"]
    assert expires.strftime("%Y-%m-%dT%H:%M:%SZ") in first["detail"]
    # The deadline to act on is the earliest end, not the latest.
    assert first["detail"].endswith(f"before {first['earliest_end_at']}")
    assert first["earliest_end_at"] == (expires - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert "claude auth login" in first["detail"]
    assert first["seconds_remaining"] != later["seconds_remaining"]


def test_once_the_login_may_have_ended_the_alert_says_now():
    r = mod.classify_claude_status(_status(loginExpiresAt=_iso(NOW + dt.timedelta(hours=30))), NOW, 72)
    assert r["status"] == "expiring_soon" and r["detail"].endswith("on the agent-api host now")


def test_an_expired_login_still_reports_the_start_of_its_range():
    r = mod.classify_claude_status(_status(loginExpiresAt="2026-12-19T00:00:00Z"), NOW, 72)
    assert (r["status"], r["earliest_end_at"]) == ("expired", "2026-12-16T00:00:00Z")


def test_ok_line_still_shows_time_left():
    r = mod.classify_claude_status(_status(loginExpiresAt=_iso(NOW + dt.timedelta(days=21, hours=16))), NOW, 72)
    assert r["status"] == "ok" and "18d 16h left" in r["detail"]


def test_logged_out_claude_is_an_alert():
    r = mod.classify_claude_status({"loggedIn": False}, NOW, 72)
    assert r["status"] == "expired" and r["alert"]


@pytest.mark.parametrize("payload", [
    _status(),                                    # OAuth login without an expiry: CLI output changed
    _status(loginExpiresAt="next tuesday"),
    _status(loginExpiresAt="2027-01-11T19:11:36"),  # no time zone: refuse to guess
    _status(loginExpiresAt=1767225600),
    _status(loginExpiresAt="9999-12-31T23:00:00-05:00"),  # overflows when moved to UTC
    ["not", "an", "object"],
])
def test_unreadable_claude_expiry_is_an_alert_not_ok(payload):
    r = mod.classify_claude_status(payload, NOW, 72)
    assert r["status"] == "unknown" and r["alert"]


def test_non_oauth_login_without_expiry_is_ok():
    r = mod.classify_claude_status({"loggedIn": True, "authMethod": "api_key"}, NOW, 72)
    assert r["status"] == "ok" and not r["alert"]


def test_unexpected_auth_method_is_not_copied_into_the_output():
    r = mod.classify_claude_status({"loggedIn": True, "authMethod": "owner@example.com"}, NOW, 72)
    assert "owner@example.com" not in r["detail"]


# --- claude: running the CLI -----------------------------------------------------------------------

def test_claude_cli_sees_only_the_environment_jobs_see(tmp_path, monkeypatch):
    # A token or config dir in the watchdog's own environment makes `claude auth status`
    # describe a login jobs never use, and hides the expiry of the file login they do use.
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(name, "from-the-watchdog-env")
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    out = json.dumps(_status(loginExpiresAt=_iso(NOW + dt.timedelta(days=20))))
    home = tmp_path / "home"
    r = mod.check_claude(_fake_claude(tmp_path, out), str(home), NOW, 72)
    assert r["status"] == "ok"
    call = json.loads((tmp_path / "call.json").read_text())
    assert call["argv"] == ["auth", "status", "--json"]
    env = {k: v for k, v in call["env"].items() if k not in ("PWD", "SHLVL", "_", "LC_CTYPE")}
    assert env == {"HOME": str(home), "PATH": os.environ["PATH"], "SSH_CONNECTION": "1"}


def test_claude_bin_falls_back_to_local_bin_when_not_on_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert mod.resolve_claude_bin(None, str(tmp_path)) == str(tmp_path / ".local" / "bin" / "claude")
    assert mod.resolve_claude_bin("/opt/claude", str(tmp_path)) == "/opt/claude"
    found = tmp_path / "empty"
    found.mkdir()
    _fake_claude(found, "{}")
    assert mod.resolve_claude_bin(None, str(tmp_path)) == str(found / "claude")


def test_claude_output_that_is_not_utf8_is_an_alert_not_a_crash(tmp_path):
    r = mod.check_claude(_fake_claude(tmp_path, "\xff\xfe{}"), str(tmp_path), NOW, 72)
    assert r["status"] == "unknown" and r["alert"]


def test_logged_out_cli_with_nonzero_exit_still_reports_expired(tmp_path):
    r = mod.check_claude(_fake_claude(tmp_path, json.dumps({"loggedIn": False}), exit_code=1), str(tmp_path), NOW, 72)
    assert r["status"] == "expired"


@pytest.mark.parametrize("stdout, exit_code", [("", 1), ("Error: something broke", 0)])
def test_claude_cli_without_json_is_an_alert(tmp_path, stdout, exit_code):
    r = mod.check_claude(_fake_claude(tmp_path, stdout, exit_code=exit_code), str(tmp_path), NOW, 72)
    assert r["status"] == "unknown" and r["alert"]
    assert stdout == "" or stdout not in r["detail"]


def test_missing_claude_cli_is_an_alert(tmp_path):
    r = mod.check_claude(str(tmp_path / "no-such-claude"), str(tmp_path), NOW, 72)
    assert r["status"] == "unknown" and "not found" in r["detail"]


def test_hung_claude_cli_times_out_as_an_alert(tmp_path):
    r = mod.check_claude(_fake_claude(tmp_path, "{}", sleep_s=10), str(tmp_path), NOW, 72, timeout_s=0.5)
    assert r["status"] == "unknown" and "timed out" in r["detail"]


# --- claude: a long-lived token configured for the service ------------------------------------------------

TOKEN = "sk-ant-oat01-MADEUP_for-tests-only"
TOKEN_STATUS = {"loggedIn": True, "authMethod": "oauth_token", "loginExpiresAt": None}


def _env_file(tmp_path, *lines):
    path = tmp_path / ".config" / "agent-api" / "env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(("API_KEY=service-key", *lines)) + "\n")
    return str(path)


def _called_env(tmp_path):
    return json.loads((tmp_path / "call.json").read_text())


@pytest.mark.parametrize("line", [f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}", f'CLAUDE_CODE_OAUTH_TOKEN="{TOKEN}"  '])
def test_configured_token_is_checked_instead_of_the_expiring_login(tmp_path, line):
    env_file = _env_file(tmp_path, line, "CLAUDE_TOKEN_EXPIRES=2027-12-20")
    r = mod.check_claude(_fake_claude(tmp_path, json.dumps(TOKEN_STATUS)), str(tmp_path), NOW, 72, env_file=env_file)
    assert r["status"] == "ok" and r["expires_at"] == "2027-12-20T00:00:00Z"
    call = _called_env(tmp_path)
    assert call["argv"] == ["auth", "status", "--json"]
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN and "API_KEY" not in call["env"]
    assert TOKEN not in json.dumps(r)


@pytest.mark.parametrize("recorded, status", [
    ("2026-12-24", "ok"), ("2026-12-23", "expiring_soon"), ("2026-12-20", "expired"), ("", "unknown"),
    (TOKEN, "unknown"), ("20/12/2027", "unknown"),
])
def test_recorded_token_expiry_drives_the_alert(recorded, status):
    r = mod.classify_claude_token(TOKEN_STATUS, recorded, NOW, 72)
    assert r["status"] == status and TOKEN not in r["detail"]
    if status in ("expiring_soon", "expired"):
        assert "claude setup-token" in r["detail"] and "auth login" not in r["detail"]


@pytest.mark.parametrize("payload", [{"loggedIn": False, "authMethod": "none"}, _status(),
                                     {"loggedIn": True, "authMethod": "api_key"}, {"loggedIn": True}, []])
def test_token_set_but_claude_picks_another_login_is_an_alert(payload):
    r = mod.classify_claude_token(payload, "2027-12-20", NOW, 72)
    assert r["status"] == "unknown" and r["alert"]


def test_variables_passed_through_to_jobs_are_seen_because_they_can_outrank_the_token(tmp_path):
    env_file = _env_file(tmp_path, f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}", "PASSTHROUGH_ENV=ANTHROPIC_API_KEY, ABSENT",
                         "ANTHROPIC_API_KEY=made-up")
    out = json.dumps({"loggedIn": True, "authMethod": "api_key"})
    r = mod.check_claude(_fake_claude(tmp_path, out), str(tmp_path), NOW, 72, env_file=env_file)
    assert r["alert"] and "api_key" in r["detail"]
    assert _called_env(tmp_path)["env"]["ANTHROPIC_API_KEY"] == "made-up"


@pytest.mark.parametrize("lines", [None, [], ["CLAUDE_CODE_OAUTH_TOKEN="], ['CLAUDE_CODE_OAUTH_TOKEN=""'],
                                   [f"#CLAUDE_CODE_OAUTH_TOKEN={TOKEN}"],
                                   ["CLAUDE_TOKEN_EXPIRES=2020-01-01", "PASSTHROUGH_ENV=API_KEY"]])
@pytest.mark.parametrize("hours_left, code", [(500, 0), (30, 1)])
def test_without_a_token_the_script_reports_the_login(tmp_path, monkeypatch, lines, hours_left, code):
    home = _home_with_agy_token(tmp_path)
    if lines is not None:
        _env_file(tmp_path / "home", *lines)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "from-the-watchdog-env")
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours_left, minutes=5)
    claude = _fake_claude(tmp_path, json.dumps(_status(loginExpiresAt=_iso(expires))))
    proc = _run_script("--claude-bin", claude, "--home", home)
    at = expires.strftime("%Y-%m-%dT%H:%M:%SZ")
    earliest = (expires - dt.timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    when = f"login may end from {earliest}, {at} at the latest"
    expected = (f"OK claude: {when} (17d 20h left)" if code == 0 else
                f'ALERT claude: {when}; run "claude auth login" on the agent-api host now')
    assert proc.returncode == code and proc.stdout.splitlines()[0] == expected
    env = {k for k in _called_env(tmp_path)["env"] if k not in ("PWD", "SHLVL", "_", "LC_CTYPE")}
    assert env == {"HOME", "PATH", "SSH_CONNECTION"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_unreadable_env_file_is_an_alert_because_the_login_in_use_is_unknown(tmp_path):
    env_file = _env_file(tmp_path, f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}")
    os.chmod(env_file, 0)
    r = mod.check_claude(_fake_claude(tmp_path, json.dumps(_status())), str(tmp_path), NOW, 72, env_file=env_file)
    assert r["status"] == "unknown" and "env file" in r["detail"]


def test_a_mistyped_env_file_path_is_an_error_not_the_login(tmp_path):
    proc = _run_script("--home", str(tmp_path), "--env-file", str(tmp_path / "typo"))
    assert proc.returncode == 2 and proc.stdout == "" and "--env-file" in proc.stderr


def test_script_finds_the_token_in_the_default_env_file_and_never_prints_it(tmp_path):
    home = _home_with_agy_token(tmp_path)
    _env_file(tmp_path / "home", f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}", "CLAUDE_TOKEN_EXPIRES=2099-01-01")
    claude = _fake_claude(tmp_path, json.dumps(TOKEN_STATUS))
    for args in ([], ["--json"]):
        proc = _run_script("--claude-bin", claude, "--home", home, *args)
        assert proc.returncode == 0 and "CLAUDE_CODE_OAUTH_TOKEN" in proc.stdout
        assert TOKEN not in proc.stdout + proc.stderr


def test_host_login_is_checked_even_when_the_service_has_a_token(tmp_path):
    # Interactive sessions use the login: a token for jobs must not hide that it is about to end.
    home = _home_with_agy_token(tmp_path)
    _env_file(tmp_path / "home", f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}", "CLAUDE_TOKEN_EXPIRES=2099-01-01")
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=30)
    claude = _fake_claude(tmp_path, json.dumps(_status(loginExpiresAt=_iso(expires))))
    proc = _run_script("--claude-bin", claude, "--home", home, "--agents", "claude", "--host-login")
    assert proc.returncode == 1 and proc.stdout.startswith("ALERT claude: login may end from ")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in _called_env(tmp_path)["env"]


def test_another_services_token_is_checked_and_the_alert_names_its_env_file(tmp_path):
    home = _home_with_agy_token(tmp_path)
    _env_file(tmp_path / "home", f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}", "CLAUDE_TOKEN_EXPIRES=2099-01-01")
    other = tmp_path / "watchers.env"
    other.write_text(f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}\nCLAUDE_TOKEN_EXPIRES=2020-01-01\n")
    claude = _fake_claude(tmp_path, json.dumps(TOKEN_STATUS))
    proc = _run_script("--claude-bin", claude, "--home", home, "--agents", "claude", "--env-file", str(other))
    assert proc.returncode == 1 and str(other) in proc.stdout and "agent-api" not in proc.stdout
    assert TOKEN not in proc.stdout + proc.stderr


def test_alert_text_is_stable_for_a_login_that_ends_at_midnight():
    payload = _status(loginExpiresAt="2026-12-24T00:00:00.000Z")
    texts = {mod.classify_claude_status(payload, NOW + dt.timedelta(microseconds=us), 72)["detail"]
             for us in (0, 1, 500000, 999999)}
    assert len(texts) == 1 and "before 2026-12-21T00:00:00Z" in texts.pop()


@pytest.mark.parametrize("content", ["", "CLAUDE_CODE_OAUTH_TOKEN=\n", f"export CLAUDE_CODE_OAUTH_TOKEN={TOKEN}\n"])
def test_a_named_env_file_without_a_token_is_an_alert_not_the_host_login(tmp_path, content):
    other = tmp_path / "watchers.env"
    other.write_text(content)
    good = _status(loginExpiresAt=_iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)))
    proc = _run_script("--claude-bin", _fake_claude(tmp_path, json.dumps(good)), "--home", str(tmp_path),
                       "--agents", "claude", "--env-file", str(other))
    assert proc.returncode == 1 and str(other) in proc.stdout and TOKEN not in proc.stdout


def test_an_api_key_in_another_services_file_is_seen_because_it_outranks_the_token(tmp_path):
    other = tmp_path / "watchers.env"
    other.write_text(f"CLAUDE_CODE_OAUTH_TOKEN={TOKEN}\nCLAUDE_TOKEN_EXPIRES=2099-01-01\nANTHROPIC_API_KEY=made-up\nX=1\n")
    claude = _fake_claude(tmp_path, json.dumps({"loggedIn": True, "authMethod": "api_key"}))
    proc = _run_script("--claude-bin", claude, "--home", str(tmp_path), "--agents", "claude", "--env-file", str(other))
    assert proc.returncode == 1 and "api_key" in proc.stdout and "made-up" not in proc.stdout
    env = _called_env(tmp_path)["env"]
    assert env["ANTHROPIC_API_KEY"] == "made-up" and "X" not in env


def test_a_bad_date_names_the_file_it_is_in():
    r = mod.classify_claude_token(TOKEN_STATUS, "soon", NOW, 72, "/etc/watchers.env")
    assert r["status"] == "unknown" and "/etc/watchers.env" in r["detail"]


def test_an_empty_env_file_path_is_an_error(tmp_path):
    assert _run_script("--home", str(tmp_path), "--env-file", "").returncode == 2


def test_host_login_and_env_file_exclude_each_other(tmp_path):
    proc = _run_script("--host-login", "--env-file", _env_file(tmp_path))
    assert proc.returncode == 2 and proc.stdout == ""


# --- agy: token file presence ----------------------------------------------------------------------

@pytest.mark.parametrize("name", ["antigravity-oauth-token", "antigravity-oauth-token-unified"])
def test_agy_token_file_present_is_ok(tmp_path, name):
    token_dir = tmp_path / ".gemini" / "antigravity-cli"
    token_dir.mkdir(parents=True)
    (token_dir / name).write_text('{"refresh_token": "do-not-print"}')
    r = mod.check_agy(str(tmp_path))
    assert r["status"] == "ok" and not r["alert"]
    assert "do-not-print" not in json.dumps(r)


def test_agy_empty_legacy_file_next_to_a_valid_unified_token_is_ok(tmp_path):
    token_dir = tmp_path / ".gemini" / "antigravity-cli"
    token_dir.mkdir(parents=True)
    (token_dir / "antigravity-oauth-token").write_text("")
    (token_dir / "antigravity-oauth-token-unified").write_text("token")
    r = mod.check_agy(str(tmp_path))
    assert r["status"] == "ok" and "antigravity-oauth-token-unified" in r["detail"]


def test_agy_missing_token_file_is_an_alert(tmp_path):
    r = mod.check_agy(str(tmp_path))
    assert r["status"] == "expired" and r["alert"]
    assert "SSH_CONNECTION=1 agy" in r["detail"]


def test_agy_empty_token_file_is_an_alert(tmp_path):
    token_dir = tmp_path / ".gemini" / "antigravity-cli"
    token_dir.mkdir(parents=True)
    (token_dir / "antigravity-oauth-token").write_text("")
    assert mod.check_agy(str(tmp_path))["status"] == "expired"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_agy_unreadable_token_file_is_an_alert(tmp_path):
    token_dir = tmp_path / ".gemini" / "antigravity-cli"
    token_dir.mkdir(parents=True)
    token = token_dir / "antigravity-oauth-token"
    token.write_text("x")
    token.chmod(0)
    try:
        assert mod.check_agy(str(tmp_path))["status"] == "unknown"
    finally:
        token.chmod(0o600)


# --- the script end to end: exit code, output, no secrets ------------------------------------------

def _home_with_agy_token(tmp_path):
    home = tmp_path / "home"
    (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text("token")
    return str(home)


def test_script_exits_zero_when_every_login_is_healthy(tmp_path):
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=20)
    claude = _fake_claude(tmp_path, json.dumps(_status(loginExpiresAt=_iso(expires))))
    proc = _run_script("--claude-bin", claude, "--home", _home_with_agy_token(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0].startswith("OK claude: login may end from ")
    assert lines[1].startswith("OK agy: ")


def test_script_exits_one_and_names_the_expiring_login(tmp_path):
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=30)
    claude = _fake_claude(tmp_path, json.dumps(_status(loginExpiresAt=_iso(expires))))
    proc = _run_script("--claude-bin", claude, "--home", _home_with_agy_token(tmp_path), "--json")
    assert proc.returncode == 1
    report = json.loads(proc.stdout)
    assert report["status"] == "alert" and report["warn_hours"] == 72
    by_agent = {r["agent"]: r for r in report["agents"]}
    assert by_agent["claude"]["status"] == "expiring_soon"
    assert 29 * 3600 < by_agent["claude"]["seconds_remaining"] <= 30 * 3600
    assert by_agent["agy"]["status"] == "ok"
    for secret in SECRET_FIELDS.values():
        assert secret not in proc.stdout + proc.stderr


def test_a_crashing_check_still_reports_an_alert(monkeypatch):
    def boom(home):
        raise RuntimeError("bug")
    monkeypatch.setattr(mod, "check_agy", boom)
    report = mod.run_checks(["agy"], "claude", "/nonexistent", 72, now=NOW)
    assert report["status"] == "alert"
    assert report["agents"][0]["status"] == "unknown" and "crashed" in report["agents"][0]["detail"]


def test_script_checks_only_the_agents_asked_for(tmp_path):
    proc = _run_script("--agents", "agy", "--home", str(tmp_path), "--claude-bin", str(tmp_path / "absent"))
    assert proc.returncode == 1
    assert proc.stdout.splitlines() == [line for line in proc.stdout.splitlines() if line.startswith("ALERT agy:")]
    assert len(proc.stdout.splitlines()) == 1


@pytest.mark.parametrize("args", [["--agents", "codex"], ["--agents", ""], ["--warn-hours", "0"],
                                  ["--warn-hours", "-3"]])
def test_script_rejects_bad_arguments(args):
    proc = _run_script(*args)
    assert proc.returncode == 2
