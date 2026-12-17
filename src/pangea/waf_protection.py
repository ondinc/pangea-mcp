"""Client-side declarative edge WAF policy validation helpers."""

from __future__ import annotations

from pathlib import PurePosixPath
import re

from .store import Fault

VALID_MODES = ("protect", "monitor", "off")
VALID_SENSITIVITIES = ("baseline", "standard", "strict")
MAX_PROTECTED_PATHS = 20
MAX_BYPASS_PATHS = 30
MAX_PATH_LENGTH = 128

_WAF_PATH_RE = re.compile(r"^/[A-Za-z0-9._/*-]{0,127}$")

def normalize_mode(value) -> str:
    if not isinstance(value, str) or value not in VALID_MODES:
        raise Fault(422, "INVALID_WAF_POLICY", "WAF mode must be 'protect', 'monitor', or 'off'")
    return value


def normalize_sensitivity(value) -> str:
    if not isinstance(value, str) or value not in VALID_SENSITIVITIES:
        raise Fault(
            422,
            "INVALID_WAF_POLICY",
            "WAF sensitivity must be 'baseline', 'standard', or 'strict'",
        )
    return value


def normalize_waf_paths(values, kind: str, limit: int) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > limit:
        raise Fault(422, "INVALID_WAF_POLICY", f"{kind} must contain at most {limit} entries")
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            raise Fault(422, "INVALID_WAF_POLICY", f"Invalid {kind} path entry")
        p = raw.strip()
        if (
            not p
            or len(p) > MAX_PATH_LENGTH
            or not _WAF_PATH_RE.fullmatch(p)
            or "//" in p
            or "**" in p
            or any(seg in (".", "..") for seg in PurePosixPath(p).parts)
        ):
            raise Fault(422, "INVALID_WAF_POLICY", f"Invalid {kind} path: {raw!r}")
        if "*" in p[:-1] or (p.endswith("*") and len(p) > 1 and not p.endswith("/*") and p != "/*"):
            raise Fault(
                422,
                "INVALID_WAF_POLICY",
                f"{kind} wildcard '*' is only supported as a trailing '/*' suffix: {raw!r}",
            )
        if p not in seen:
            seen.add(p)
            cleaned.append(p)
    return sorted(cleaned)


def validate_waf_config(raw: object) -> dict:
    """Validate declarative WAF configuration (for example from pangea.yaml)."""
    if not isinstance(raw, dict):
        raise ValueError("pangea.yaml waf section must be a mapping")
    allowed = {"mode", "sensitivity", "protected_paths", "bypass_paths"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"Unsupported waf fields: {sorted(unknown)}")
    mode = raw.get("mode", "protect")
    sensitivity = raw.get("sensitivity", "baseline")
    try:
        norm_mode = normalize_mode(mode)
        norm_sens = normalize_sensitivity(sensitivity)
        norm_prot = normalize_waf_paths(raw.get("protected_paths", []), "protected_paths", MAX_PROTECTED_PATHS)
        norm_byp = normalize_waf_paths(raw.get("bypass_paths", []), "bypass_paths", MAX_BYPASS_PATHS)
    except Fault as exc:
        raise ValueError(exc.message) from None
    return {
        "mode": norm_mode,
        "sensitivity": norm_sens,
        "protected_paths": norm_prot,
        "bypass_paths": norm_byp,
    }
