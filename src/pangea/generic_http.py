"""Client-side `http` section validator for `pangea.yaml` preflight checks."""

import re

from .config import Fault

DEFAULT_WEB_SCRATCH_MIB = 128
MIN_WEB_SCRATCH_MIB = 128
MAX_WEB_SCRATCH_MIB = 32768
DEFAULT_RUNTIME_CLASS = "gvisor"
ALLOWED_STORAGE_CLASSES = frozenset(("longhorn", "longhorn-single", "local-path"))
DEFAULT_STORAGE_CLASS = "longhorn"
VALID_RUNTIME_CLASSES = frozenset(("gvisor", "runc"))

_REQUIRED = {"port", "persistent_data", "health_path"}
_OPTIONAL = {
    "resources",
    "scratch_mib",
    "environment",
    "storage_gib",
    "storage_class",
    "litestream",
    "rollout",
    "service_bindings",
    "autoscaling",
    "processes",
    "redis",
    "managed_redis",
    "postgres",
    "purge_after_stopped_seconds",
    "runtime_class",
    "session_only",
}


def validate_config(value):
    """Validate client-side `pangea.yaml` `http` configuration without server dependencies."""
    value = {"port": 8080, "persistent_data": False, "health_path": "/"} if value is None else value
    if (
        not isinstance(value, dict)
        or not _REQUIRED <= set(value)
        or set(value) - _REQUIRED - _OPTIONAL
        or type(value["port"]) is not int
        or not 1024 <= value["port"] <= 65535
        or type(value["persistent_data"]) is not bool
        or not isinstance(value["health_path"], str)
        or not re.fullmatch(r"/[A-Za-z0-9/_-]{0,127}", value["health_path"])
    ):
        raise Fault(422, "INVALID_HTTP_CONFIG", "Invalid HTTP runtime configuration")

    cleaned = dict(value)

    if "session_only" in cleaned:
        so = cleaned["session_only"]
        if so is None or so is False:
            cleaned.pop("session_only", None)
        elif type(so) is not bool:
            raise Fault(422, "INVALID_HTTP_CONFIG", "session_only must be a boolean")
        else:
            if cleaned["persistent_data"] is True:
                raise Fault(422, "INVALID_HTTP_CONFIG", "session_only cannot be combined with persistent_data")
            if cleaned.get("autoscaling") is not None:
                raise Fault(422, "INVALID_HTTP_CONFIG", "session_only cannot be combined with autoscaling")
            if cleaned.get("processes"):
                raise Fault(422, "INVALID_HTTP_CONFIG", "session_only cannot be combined with processes")
            for key in ("redis", "managed_redis", "postgres", "litestream"):
                if cleaned.get(key) is not None:
                    raise Fault(422, "INVALID_HTTP_CONFIG", f"session_only cannot be combined with {key}")

    if "storage_class" in cleaned:
        sc = cleaned["storage_class"]
        if sc is None:
            cleaned.pop("storage_class", None)
        elif not isinstance(sc, str) or sc not in ALLOWED_STORAGE_CLASSES or cleaned["persistent_data"] is not True:
            raise Fault(
                422,
                "INVALID_HTTP_CONFIG",
                "storage_class must be longhorn, longhorn-single, or local-path with persistent_data=true",
            )
        elif sc == DEFAULT_STORAGE_CLASS:
            cleaned.pop("storage_class", None)

    if "litestream" in cleaned:
        ls = cleaned["litestream"]
        if ls is None:
            cleaned.pop("litestream", None)
        elif cleaned["persistent_data"] is not True:
            raise Fault(422, "INVALID_HTTP_CONFIG", "litestream requires persistent_data=true")

    if "runtime_class" in cleaned:
        rc = cleaned["runtime_class"]
        if rc is None or rc == DEFAULT_RUNTIME_CLASS:
            cleaned.pop("runtime_class", None)
        elif not isinstance(rc, str) or rc not in VALID_RUNTIME_CLASSES:
            raise Fault(422, "INVALID_HTTP_CONFIG", "runtime_class must be gvisor or runc")

    if "scratch_mib" in cleaned:
        scratch = cleaned["scratch_mib"]
        if scratch is None:
            cleaned.pop("scratch_mib", None)
        elif type(scratch) is not int or not MIN_WEB_SCRATCH_MIB <= scratch <= MAX_WEB_SCRATCH_MIB:
            raise Fault(422, "INVALID_HTTP_CONFIG", "Web scratch_mib must be an integer between 128 and 32768")
        elif scratch == DEFAULT_WEB_SCRATCH_MIB:
            cleaned.pop("scratch_mib", None)

    if "storage_gib" in cleaned:
        sg = cleaned["storage_gib"]
        if sg is None:
            cleaned.pop("storage_gib", None)
        elif cleaned["persistent_data"] is not True or type(sg) is not int or not 1 <= sg <= 256:
            raise Fault(422, "INVALID_HTTP_CONFIG", "Persistent storage must be 1-256 GiB and enabled")
        if cleaned.get("storage_gib") == 1:
            cleaned.pop("storage_gib", None)

    if "purge_after_stopped_seconds" in cleaned:
        ttl = cleaned["purge_after_stopped_seconds"]
        if ttl is None:
            cleaned.pop("purge_after_stopped_seconds", None)
        elif (
            type(ttl) is not int
            or not 60 <= ttl <= 365 * 86400
            or cleaned["persistent_data"] is not False
            or cleaned.get("redis")
            or cleaned.get("autoscaling")
        ):
            raise Fault(
                422,
                "INVALID_HTTP_CONFIG",
                "Automatic stopped purge requires 60-31536000s on a stateless single-instance HTTP app",
            )

    return cleaned
