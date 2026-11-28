import json
import logging
import os
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

DEFAULT_OPENSHELL_POLICY_PATH = "~/.config/openshell/agent-api-policy.yaml"

logger = logging.getLogger("agent-api.config")


class Settings(BaseModel):
    api_key: str = Field(default="", description="Shared secret for API key authentication")
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8090)
    trusted_networks: List[str] = Field(
        default_factory=lambda: ["127.0.0.1/32", "::1/128", "127.0.0.0/8"]
    )
    max_concurrency: int = Field(default=3)
    job_timeout: int = Field(default=120)
    wait_default: int = Field(default=60)
    wait_max: int = Field(default=90)
    db_path: str = Field(default="./data/jobs.db")
    work_root: str = Field(default="/var/tmp/agent-api/jobs")
    backoff_base: float = Field(default=5.0)
    backoff_max: float = Field(default=300.0)
    max_attempts: int = Field(default=5)
    max_attachment_bytes: int = Field(default=25 * 1024 * 1024)  # 25MB
    max_total_bytes: int = Field(default=90 * 1024 * 1024)       # 90MB
    agy_default_model: Optional[str] = Field(default=None)
    claude_default_model: Optional[str] = Field(default=None)
    default_agent: str = Field(default="agy")
    passthrough_env: str = Field(default="")
    keep_workspace_on_failure: bool = Field(default=False)
    sandbox_enabled: bool = Field(default=True)
    agent_flags: Dict[str, str] = Field(default_factory=dict)
    model_prices: Dict[str, Any] = Field(default_factory=dict)
    claude_disallowed_tools: str = Field(default="Bash,WebFetch")
    rate_limit_patterns: List[str] = Field(
        default_factory=lambda: [
            r"429",
            r"rate.?limit",
            r"RESOURCE_EXHAUSTED",
            r"QuotaFailure",
            r"quota",
            r"overloaded",
            r"too many requests",
            r"try again later",
        ]
    )
    recover_successes: int = Field(default=3)
    allow_mock_agent: bool = Field(default=False)
    sandbox_backend: str = Field(default="bwrap")
    bwrap_enabled: bool = Field(default=True)
    allow_unconfined: bool = Field(default=False)
    egress_restrict: bool = Field(default=False)
    openshell_policy_path: str = Field(default=DEFAULT_OPENSHELL_POLICY_PATH)
    openshell_image: str = Field(default="agent-api-sandbox:latest")
    api_keys: str = Field(default="")
    rate_limit_per_min: int = Field(default=60)
    max_pending_jobs: int = Field(default=100)
    log_level: str = Field(default="INFO")
    log_prompt_chars: int = Field(default=200)
    job_retention_days: int = Field(default=30)
    agy_usage_cmd: str = Field(default="agy -p /usage")
    agy_quota_ttl_s: int = Field(default=300)
    session_work_root: str = Field(default="/var/tmp/agent-api/sessions")
    session_idle_timeout: int = Field(default=900)
    session_idle_max: int = Field(default=3600)
    session_turn_timeout: int = Field(default=120)
    session_max_lifetime: int = Field(default=86400)
    max_active_sessions: int = Field(default=10)
    max_queued_turns_per_session: int = Field(default=3)
    default_effort: Optional[str] = Field(default=None)


def get_settings() -> Settings:

    api_key = os.environ.get("API_KEY", "")
    api_keys = os.environ.get("API_KEYS", "")
    if not api_key and not api_keys:
        raise ValueError("API_KEY or API_KEYS environment variable is required and cannot be empty")

    trusted_nets_raw = os.environ.get("TRUSTED_NETWORKS", "127.0.0.1/32,::1/128,127.0.0.0/8")
    trusted_networks = [net.strip() for net in trusted_nets_raw.split(",") if net.strip()]

    # Parse JOB_RETENTION (e.g., "30d" or "30")
    retention_raw = os.environ.get("JOB_RETENTION", "30d").lower().replace("d", "").strip()
    try:
        job_retention_days = int(retention_raw)
    except ValueError:
        job_retention_days = 30

    if "AGY_SANDBOX_FLAGS" in os.environ:
        logger.warning("AGY_SANDBOX_FLAGS is deprecated and ignored; use AGENT_FLAGS_AGY instead")

    agent_flags: Dict[str, str] = {}
    for key, value in os.environ.items():
        if key.startswith("AGENT_FLAGS_"):
            agent_name = key[len("AGENT_FLAGS_"):].lower()
            agent_flags[agent_name] = value

    model_prices: Dict[str, Any] = {}
    raw_model_prices = os.environ.get("MODEL_PRICES", "")
    if raw_model_prices:
        try:
            parsed = json.loads(raw_model_prices)
            if isinstance(parsed, dict):
                model_prices = {k.lower(): v for k, v in parsed.items()}
        except Exception as exc:
            logger.warning(f"Failed to parse MODEL_PRICES JSON: {exc}")

    sandbox_backend = os.environ.get("SANDBOX_BACKEND", "bwrap").strip().lower() or "bwrap"
    if sandbox_backend not in ("bwrap", "openshell", "none"):
        raise ValueError("SANDBOX_BACKEND must be bwrap, openshell, or none")

    return Settings(
        api_key=api_key,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8090")),
        trusted_networks=trusted_networks,
        max_concurrency=int(os.environ.get("MAX_CONCURRENCY", "3")),
        job_timeout=int(os.environ.get("JOB_TIMEOUT", "120")),
        wait_default=int(os.environ.get("WAIT_DEFAULT", "60")),
        wait_max=int(os.environ.get("WAIT_MAX", "90")),
        db_path=os.environ.get("DB_PATH", "./data/jobs.db"),
        work_root=os.environ.get("WORK_ROOT", "/var/tmp/agent-api/jobs"),
        backoff_base=float(os.environ.get("BACKOFF_BASE", "5.0")),
        backoff_max=float(os.environ.get("BACKOFF_MAX", "300.0")),
        max_attempts=int(os.environ.get("MAX_ATTEMPTS", "5")),
        max_attachment_bytes=int(os.environ.get("MAX_ATTACHMENT_BYTES", str(25 * 1024 * 1024))),
        max_total_bytes=int(os.environ.get("MAX_TOTAL_BYTES", str(90 * 1024 * 1024))),
        agy_default_model=os.environ.get("AGY_DEFAULT_MODEL"),
        claude_default_model=os.environ.get("CLAUDE_DEFAULT_MODEL"),
        default_agent=os.environ.get("DEFAULT_AGENT", "agy"),
        passthrough_env=os.environ.get("PASSTHROUGH_ENV", ""),
        keep_workspace_on_failure=os.environ.get("KEEP_WORKSPACE_ON_FAILURE", "0").lower() in ("1", "true", "yes"),
        sandbox_enabled=os.environ.get("SANDBOX_ENABLED", "1").lower() in ("1", "true", "yes"),
        agent_flags=agent_flags,
        model_prices=model_prices,
        claude_disallowed_tools=os.environ.get("CLAUDE_DISALLOWED_TOOLS", "Bash,WebFetch"),
        recover_successes=int(os.environ.get("RECOVER_SUCCESSES", "3")),
        allow_mock_agent=os.environ.get("ALLOW_MOCK_AGENT", "0").lower() in ("1", "true", "yes"),
        sandbox_backend=sandbox_backend,
        bwrap_enabled=os.environ.get("BWRAP_ENABLED", "1").lower() in ("1", "true", "yes"),
        allow_unconfined=os.environ.get("ALLOW_UNCONFINED", "0").lower() in ("1", "true", "yes"),
        egress_restrict=os.environ.get("EGRESS_RESTRICT", "0").lower() in ("1", "true", "yes"),
        openshell_policy_path=os.environ.get("OPENSHELL_POLICY_PATH", DEFAULT_OPENSHELL_POLICY_PATH),
        openshell_image=os.environ.get("OPENSHELL_IMAGE", "agent-api-sandbox:latest"),
        api_keys=os.environ.get("API_KEYS", ""),
        rate_limit_per_min=int(os.environ.get("RATE_LIMIT_PER_MIN", "60")),
        max_pending_jobs=int(os.environ.get("MAX_PENDING_JOBS", "100")),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        log_prompt_chars=int(os.environ.get("LOG_PROMPT_CHARS", "200")),
        job_retention_days=job_retention_days,
        agy_usage_cmd=os.environ.get("AGY_USAGE_CMD", "agy -p /usage"),
        agy_quota_ttl_s=int(os.environ.get("AGY_QUOTA_TTL_S", "300")),
        session_work_root=os.environ.get("SESSION_WORK_ROOT", "/var/tmp/agent-api/sessions"),
        session_idle_timeout=int(os.environ.get("SESSION_IDLE_TIMEOUT", "900")),
        session_idle_max=int(os.environ.get("SESSION_IDLE_MAX", "3600")),
        session_turn_timeout=int(os.environ.get("SESSION_TURN_TIMEOUT", "120")),
        session_max_lifetime=int(os.environ.get("SESSION_MAX_LIFETIME", "86400")),
        max_active_sessions=int(os.environ.get("MAX_ACTIVE_SESSIONS", "10")),
        max_queued_turns_per_session=int(os.environ.get("MAX_QUEUED_TURNS_PER_SESSION", "3")),
        default_effort=os.environ.get("DEFAULT_EFFORT") or None,
    )








