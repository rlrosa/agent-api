import difflib
import logging
import os
import shutil
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional
from pydantic import BaseModel, Field
from app.config import get_settings

logger = logging.getLogger("agent-api.agents")


class AgentSpec(BaseModel):
    name: str
    binary_name: str
    prompt_delivery: str  # "argv" or "stdin"
    supports_model_flag: bool
    default_model: Optional[str] = None
    default_flags: str = ""
    # Model fallback: ordered (cheapest-first) allowlist and the stderr/error phrases that
    # mean "the CLI rejected the model". Empty `models` or markers => no fallback for this agent
    # (this is the per-agent opt-out; there is deliberately no global setting).
    models: List[str] = Field(default_factory=list)
    unknown_model_markers: List[str] = Field(default_factory=list)


# Note: The ordering of VALID_AGY_MODELS and VALID_CLAUDE_MODELS is load-bearing
# for cost safety. Ambiguous inputs scoring within 0.10 of the best fuzzy match
# resolve to whichever candidate appears earliest in these lists (cheapest-first).
VALID_AGY_MODELS = [
    "gemini-4-hydrogen",
    "gemini-4-hydrogen-low",
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-high",
    "gemini-4-neon",
    "gemini-4-neon-low",
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "claude-sonnet-5-5",
    "claude-sonnet-5-5-low",
    "claude-sonnet-5-5-medium",
    "claude-sonnet-5-5-high",
    "claude-opus-5-5",
    "claude-opus-5-5-low",
    "claude-opus-5-5-medium",
    "claude-opus-5-5-high",
    "gpt-oss-120b",
    "gpt-oss-120b-medium",
]

LEGACY_AGY_MODEL_ALIASES = {
    # Bare "gemini" would otherwise fuzzy-match the shorter (pricier) neon name
    # just outside the 0.10 tie-break window; pin it to the cheapest model.
    "gemini": "gemini-4-hydrogen",
    "gemini-4-argon": "gemini-4-neon",
    "gemini-4-argon-low": "gemini-4-neon-low",
    "gemini-4-argon-medium": "gemini-4-neon-medium",
    "gemini-4-argon-high": "gemini-4-neon-high",
    "gemini-3.8-flash": "gemini-4-hydrogen",
    "gemini-3.8-flash-low": "gemini-4-hydrogen-low",
    "gemini-3.8-flash-medium": "gemini-4-hydrogen-medium",
    "gemini-3.8-flash-high": "gemini-4-hydrogen-high",
    "gemini-3.6-flash": "gemini-4-hydrogen",
    "gemini-3.6-flash-low": "gemini-4-hydrogen-low",
    "gemini-3.6-flash-medium": "gemini-4-hydrogen-medium",
    "gemini-3.6-flash-high": "gemini-4-hydrogen-high",
}

VALID_CLAUDE_MODELS = [
    "claude-haiku-4-5",
    "claude-haiku-5-5",
    "claude-sonnet-5",
    "claude-opus-4-8",
    "claude-opus-5",
]

VALID_EFFORTS = [
    "low",
    "medium",
    "high",
]


def resolve_model(agent: str, raw_model: Optional[str]) -> str:
    """
    Fuzzy resolves caller-supplied model string against supported model literals.
    Returns a safe, hardcoded literal string from the supported set.
    """
    settings = get_settings()
    if agent in ("agy", "mock_agy_session"):
        supported = VALID_AGY_MODELS
        default = settings.agy_default_model or "gemini-4-hydrogen-low"
        # An operator override may still use a retired name: honour it via the legacy alias.
        for legacy_k, legacy_v in LEGACY_AGY_MODEL_ALIASES.items():
            if default.lower() == legacy_k.lower():
                default = legacy_v
                break
    elif agent in ("claude", "mock_claude_session"):
        supported = VALID_CLAUDE_MODELS
        default = settings.claude_default_model or "claude-sonnet-5"
    else:
        return "default"

    if default not in supported:
        default = supported[0]

    if not raw_model:
        return default

    raw = raw_model.strip()

    # Legacy back-compat alias mapping (applied BEFORE exact and fuzzy matching)
    if agent == "agy":
        for legacy_k, legacy_v in LEGACY_AGY_MODEL_ALIASES.items():
            if raw.lower() == legacy_k.lower():
                logger.info(f"Legacy agy model alias: requested '{raw}' -> aliased '{legacy_v}'")
                return legacy_v

    # Exact match check (case-insensitive)
    for s in supported:
        if s.lower() == raw.lower():
            return s

    # Fuzzy match with cheapest-wins tie-break (cutoff = 0.40)
    # Collect all candidates scoring >= 0.40, then pick the earliest in supported
    # list among those within 0.10 of the best score.
    scored = []
    raw_lower = raw.lower()
    for s in supported:
        score = difflib.SequenceMatcher(None, raw_lower, s.lower()).ratio()
        if score >= 0.40:
            scored.append((s, score))

    if scored:
        best_score = max(score for _, score in scored)
        threshold = best_score - 0.10
        for s in supported:
            for cand, score in scored:
                if cand == s and score >= threshold:
                    return cand

    # Safe fallback: no match or poor match lands on default model
    return default


_MODEL_FALLBACKS: Dict[str, Dict[str, Any]] = {}
_MODEL_FALLBACKS_LOCK = threading.Lock()


def _agent_spec(agent: str) -> Optional[AgentSpec]:
    entry = AGENTS.get(agent)
    return entry["spec"] if entry else None


def is_unknown_model_error(agent: str, *texts: Optional[str]) -> bool:
    """True if the agent's CLI rejected the model name, per that agent's markers.
    Callers must pass stderr/error only, never stdout (agent output is data)."""
    spec = _agent_spec(agent)
    if not spec or not spec.unknown_model_markers:
        return False
    blob = "\n".join(t for t in texts if t).lower()
    return any(m.lower() in blob for m in spec.unknown_model_markers)


def _provider_families(spec: AgentSpec, provider: str) -> List[str]:
    """Distinct tier-stripped base families of one provider, in allowlist (cheapest-first) order."""
    fams: List[str] = []
    for m in spec.models:
        base = strip_model_tier(m)
        if m.split("-", 1)[0] == provider and base not in fams:
            fams.append(base)
    return fams


def next_fallback_model(agent: str, failed_model: str) -> Optional[str]:
    """
    Pick the replacement for a model the agent no longer recognises, from that agent's own
    `spec.models`. Rule: same provider prefix (never cross vendors), same tier suffix, and the
    NEAREST family after the failed one in the cheapest-first list (one step up in price, never a
    silent downgrade); if there is none, the nearest family before it.
    Returns a literal from the allowlist or None.
    """
    spec = _agent_spec(agent)
    if not spec or not spec.models:
        return None
    base = strip_model_tier(failed_model)
    tier = failed_model[len(base):]  # "-low" / "" ...
    fams = _provider_families(spec, failed_model.split("-", 1)[0])
    if base not in fams:
        return None
    i = fams.index(base)
    for cand_base in fams[i + 1:] + fams[:i][::-1]:
        cand = cand_base + tier
        if cand in spec.models:
            return cand
    return None


def model_fallback_direction(agent: str, failed_model: str, used_model: str) -> str:
    """'up' (pricier), 'down' (cheaper) or 'same', from allowlist order (cheapest-first)."""
    spec = _agent_spec(agent)
    if not spec:
        return "same"
    fams = _provider_families(spec, failed_model.split("-", 1)[0])
    fb, ub = strip_model_tier(failed_model), strip_model_tier(used_model)
    if fb not in fams or ub not in fams or fb == ub:
        return "same"
    return "up" if fams.index(ub) > fams.index(fb) else "down"


def record_model_fallback(agent: str, failed: str, used: str) -> None:
    # Called from the event loop and guarded by a lock; bounded by (agents x allowlist size) keys.
    direction = model_fallback_direction(agent, failed, used)
    with _MODEL_FALLBACKS_LOCK:
        entry = _MODEL_FALLBACKS.setdefault(f"{agent}:{failed}", {"to": used, "count": 0, "last_at": 0.0})
        entry.update(to=used, last_at=time.time(), direction=direction)
        entry["count"] += 1


def get_model_fallbacks() -> Dict[str, Dict[str, Any]]:
    with _MODEL_FALLBACKS_LOCK:
        return {k: dict(v) for k, v in _MODEL_FALLBACKS.items()}


def resolve_effort(raw_effort: Optional[str]) -> str:
    """
    Fuzzy resolves caller-supplied effort string against supported effort literals ('low', 'medium', 'high').
    Returns a safe, hardcoded literal string from VALID_EFFORTS.
    """
    if not raw_effort:
        return "low"

    raw = raw_effort.strip().lower()

    # Exact match check
    if raw in VALID_EFFORTS:
        return raw

    # Fuzzy match using stdlib difflib (cutoff = 0.4)
    matches = difflib.get_close_matches(raw, VALID_EFFORTS, n=1, cutoff=0.4)
    if matches:
        return matches[0]

    # Safe fallback: land on default effort 'low'
    return "low"


def validate_agent_model(agent: str, model: Optional[str]) -> str:
    return resolve_model(agent, model)


def get_agent_flags(agent_name: str) -> List[str]:
    settings = get_settings()
    if not settings.sandbox_enabled:
        return []

    if agent_name in settings.agent_flags:
        flags_str = settings.agent_flags[agent_name]
    else:
        spec = AGENTS.get(agent_name, {}).get("spec")
        flags_str = spec.default_flags if spec else ""

    return [f for f in flags_str.split() if f]


def strip_model_tier(model_name: str) -> str:
    for suffix in ("-low", "-medium", "-high"):
        if model_name.endswith(suffix):
            return model_name[:-len(suffix)]
    return model_name


def build_agy_argv(
    prompt: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    workspace_path: Optional[str] = None,
) -> List[str]:
    spec = AGENTS["agy"]["spec"]
    cmd = ["agy", "-p", prompt]

    resolved_model = resolve_model("agy", model)
    if effort:
        base = strip_model_tier(resolved_model)
        resolved_eff = resolve_effort(effort)
        cmd.extend(["--model", base, "--effort", resolved_eff])
    else:
        cmd.extend(["--model", resolved_model])

    cmd.extend(get_agent_flags("agy"))

    if workspace_path:
        cmd.extend(["--add-dir", workspace_path])

    cmd.extend(["--output-format", "json"])
    return cmd


def build_claude_argv(
    prompt: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    workspace_path: Optional[str] = None,
) -> List[str]:
    spec = AGENTS["claude"]["spec"]
    cmd = ["claude", "-p"]

    settings = get_settings()
    raw_model = model or settings.claude_default_model or spec.default_model

    if raw_model:
        resolved_model = resolve_model("claude", raw_model)
        cmd.extend(["--model", resolved_model])

    if effort:
        resolved_eff = resolve_effort(effort)
        cmd.extend(["--effort", resolved_eff])

    cmd.extend(get_agent_flags("claude"))

    cmd.extend(["--output-format", "json"])
    return cmd


def build_codex_argv(
    prompt: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
    workspace_path: Optional[str] = None,
) -> List[str]:
    raise NotImplementedError("codex agent is not installed on this system")


def resolve_effective_session_model(
    agent: str,
    model: Optional[str] = None,
    effort: Optional[str] = None,
) -> Optional[str]:
    """Return the exact model name launched by the session argv builder (or None when omitted on CLI)."""
    if agent == "agy":
        resolved_model = resolve_model("agy", model)
        return strip_model_tier(resolved_model) if effort else resolved_model
    if agent == "claude":
        settings = get_settings()
        spec = AGENTS["claude"]["spec"]
        raw_model = model or settings.claude_default_model or spec.default_model
        return resolve_model("claude", raw_model) if raw_model else None
    return model


def build_agy_session_argv(
    model: Optional[str] = None,
    effort: Optional[str] = None,
    workspace_path: Optional[str] = None,
) -> List[str]:
    # Note: Do NOT pass -p in agy stream-json mode (agy drops -p and listens strictly on stdin).
    cmd = ["agy", "--input-format", "stream-json", "--output-format", "stream-json"]
    eff_model = resolve_effective_session_model("agy", model=model, effort=effort)
    if effort:
        resolved_eff = resolve_effort(effort)
        cmd.extend(["--model", eff_model, "--effort", resolved_eff])
    else:
        cmd.extend(["--model", eff_model])

    cmd.extend(get_agent_flags("agy"))
    if workspace_path:
        cmd.extend(["--add-dir", workspace_path])
    return cmd


def build_claude_session_argv(
    model: Optional[str] = None,
    effort: Optional[str] = None,
    workspace_path: Optional[str] = None,
) -> List[str]:
    # Note: claude 2.1+ requires both -p (--print) and --verbose when using --output-format stream-json.
    # --include-partial-messages adds `stream_event` text deltas, which feed ?stream=true progress (SSE);
    # the non-stream path ignores them and still reads only the final `result` line.
    cmd = [
        "claude", "-p", "--verbose", "--input-format", "stream-json", "--output-format", "stream-json",
        "--include-partial-messages",
    ]

    eff_model = resolve_effective_session_model("claude", model=model, effort=effort)
    if eff_model:
        cmd.extend(["--model", eff_model])
    if effort:
        cmd.extend(["--effort", resolve_effort(effort)])

    cmd.extend(get_agent_flags("claude"))
    return cmd


AGENTS: Dict[str, Dict] = {
    "agy": {
        "spec": AgentSpec(
            name="agy",
            binary_name="agy",
            prompt_delivery="argv",
            supports_model_flag=True,
            default_model=None,
            default_flags="--sandbox",
            models=VALID_AGY_MODELS,
            unknown_model_markers=[
                "is not recognized as a known model",
                "invalid model selection",
            ],
        ),
        "argv_builder": build_agy_argv,
        "session_argv_builder": build_agy_session_argv,
    },
    "claude": {
        "spec": AgentSpec(
            name="claude",
            binary_name="claude",
            prompt_delivery="stdin",
            supports_model_flag=True,
            default_model=None,
            default_flags="--allowed-tools View,Read --permission-mode dontAsk",
            models=VALID_CLAUDE_MODELS,
            # The human-readable error goes to stdout; this marker is the stderr one.
            unknown_model_markers=["[claude-code:unrecognized_model]"],
        ),
        "argv_builder": build_claude_argv,
        "session_argv_builder": build_claude_session_argv,
    },
    "codex": {
        "spec": AgentSpec(
            name="codex",
            binary_name="codex",
            prompt_delivery="argv",
            supports_model_flag=False,
            default_model=None,
            default_flags="",
        ),
        "argv_builder": build_codex_argv,
        "session_argv_builder": None,
    },
    "mock_429": {
        "spec": AgentSpec(
            name="mock_429",
            binary_name="mock_429",
            prompt_delivery="argv",
            supports_model_flag=False,
            default_model=None,
            default_flags="",
        ),
        "argv_builder": None,
        "session_argv_builder": None,
    },
    "mock_agy_session": {
        "spec": AgentSpec(
            name="mock_agy_session",
            binary_name="python3",
            prompt_delivery="stdin",
            supports_model_flag=True,
            default_model=None,
            default_flags="",
        ),
        "argv_builder": None,
        "session_argv_builder": lambda model=None, effort=None, workspace_path=None: [
            sys.executable,
            "-u",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures", "mock_stream_agent.py")),
            "--mode",
            "agy",
        ],
    },
    "mock_claude_session": {
        "spec": AgentSpec(
            name="mock_claude_session",
            binary_name="python3",
            prompt_delivery="stdin",
            supports_model_flag=True,
            default_model=None,
            default_flags="",
        ),
        "argv_builder": None,
        "session_argv_builder": lambda model=None, effort=None, workspace_path=None: [
            sys.executable,
            "-u",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures", "mock_stream_agent.py")),
            "--mode",
            "claude",
        ],
    },
}


def get_agent_availability() -> Dict[str, Dict[str, Any]]:
    result = {}
    settings = get_settings()

    for agent_name, info in AGENTS.items():
        if agent_name in ("mock_429", "mock_agy_session", "mock_claude_session"):
            result[agent_name] = {
                "available": settings.allow_mock_agent,
                "path": sys.executable if settings.allow_mock_agent else None,
            }
            continue

        cmd = info["spec"].binary_name
        path = shutil.which(cmd)
        result[agent_name] = {
            "available": path is not None,
            "path": path,
        }
    return result


def ensure_available(agent_name: str) -> str:
    if agent_name not in AGENTS:
        raise ValueError(f"Unknown agent: '{agent_name}'")

    settings = get_settings()
    if agent_name in ("mock_429", "mock_agy_session", "mock_claude_session"):
        if not settings.allow_mock_agent:
            raise ValueError(f"Agent '{agent_name}' is unavailable (ALLOW_MOCK_AGENT disabled)")
        return sys.executable

    cmd = AGENTS[agent_name]["spec"].binary_name
    path = shutil.which(cmd)
    if not path:
        raise ValueError(f"Agent '{agent_name}' (command '{cmd}') is not installed or not found on PATH")

    return path

