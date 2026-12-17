"""Universal, idempotent PR preview and stateless app teardown primitives.

Operates strictly through the standard Pangea HTTPS API (`/v1/...`) with zero
tenant-specific assumptions, pairing cleanly with standard GitHub Actions
`pull_request` (`labeled` / `unlabeled` / `synchronize` / `reopened` / `closed`)
and `workflow_dispatch` triggers.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time
import uuid

import yaml

from .cli_capability import require_http_capability
from .source import snapshot, validate_dockerfile_relpath
from .templates import HTTP

PROJECT_ID_RE = re.compile(r"^prj_[0-9a-f]{32}$")
PROJECT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
SECRET_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
SECRET_SET_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
RETRYABLE_PROVISION_ERRORS = frozenset((
    "PROVISIONING_FAILED",
    "REGISTRY_CONFIRMATION_PENDING",
    "PROVISIONING_ADMISSION_TIMEOUT",
    "RUNTIME_NOT_READY",
    "HOSTING_NOT_READY",
    "USAGE_UNAVAILABLE",
))


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _error_code(exc: ValueError) -> str | None:
    try:
        parsed = json.loads(str(exc))
    except ValueError:
        return None
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict) and isinstance(err.get("code"), str):
            return err["code"]
    return None


def normalize_base_name(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    if not cleaned:
        return "app"
    if not cleaned[0].isalpha():
        cleaned = "app-" + cleaned
    return cleaned[:32].rstrip("-") or "app"


def expand_template(template: str, *, base: str, pr: int) -> str:
    """Safely expand {base}, {pr}, and {number} without str.format traversal."""
    return (
        template.replace("{base}", base)
        .replace("{pr}", str(pr))
        .replace("{number}", str(pr))
    )


def resolve_preview_name(
    *,
    pr: int,
    name: str | None = None,
    base_name: str | None = None,
    name_template: str = "{base}-pr-{pr}",
    base_project: dict | None = None,
    directory: Path | None = None,
) -> tuple[str, str]:
    if type(pr) is not int or not (1 <= pr <= 9_999_999):
        raise ValueError("pr must be a positive integer (1..9999999)")
    if base_name is not None:
        if not isinstance(base_name, str) or not base_name.strip():
            raise ValueError("base_name must be a non-empty string")
        base = normalize_base_name(base_name)
    elif isinstance(base_project, dict) and isinstance(base_project.get("name"), str) and base_project["name"]:
        base = normalize_base_name(base_project["name"])
    elif directory is not None:
        base = normalize_base_name(directory.resolve().name)
    else:
        base = "app"

    if name is not None:
        if not isinstance(name, str) or not PROJECT_NAME_RE.fullmatch(name):
            raise ValueError("Invalid preview project name; expected 2-40 lowercase letters, digits, or hyphens starting with a letter")
        return name, base

    if not isinstance(name_template, str) or not name_template.strip():
        raise ValueError("name_template must be a non-empty string")
    candidate = expand_template(name_template, base=base, pr=pr)
    if len(candidate) > 40 and "{base}" in name_template:
        overhead = len(expand_template(name_template, base="", pr=pr))
        trimmed = base[: max(1, 40 - overhead)].rstrip("-") or "a"
        candidate = expand_template(name_template, base=trimmed, pr=pr)
    if not PROJECT_NAME_RE.fullmatch(candidate):
        raise ValueError(
            f"Resolved preview name {candidate!r} is invalid; expected 2-40 lowercase letters, digits, or hyphens starting with a letter"
        )
    return candidate, base


PREVIEW_ALLOWED_KEYS = frozenset({
    "base_name",
    "name_template",
    "dockerfile",
    "idle_pool",
    "domains",
    "github_repository_id",
    "no_alias",
    "alias",
    "ttl_stopped_seconds",
    "wait_seconds",
    "secret_sets",
    "http",
})
PREVIEW_HTTP_ALLOWED_KEYS = frozenset({
    "port",
    "health_path",
    "rollout",
    "resources",
    "scratch_mib",
    "service_bindings",
    "environment",
    "processes",
    "purge_after_stopped_seconds",
    "persistent_data",
    "storage_gib",
    "redis",
})


def _load_repo_yaml(directory: Path | None) -> dict | None:
    if directory is None:
        return None
    yaml_path = directory / "pangea.yaml"
    if yaml_path.is_symlink():
        raise ValueError("pangea.yaml must be a regular file, not a symlink")
    if not yaml_path.exists():
        return None
    if not yaml_path.is_file():
        raise ValueError("pangea.yaml must be a regular file")
    try:
        cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError("pangea.yaml contains invalid YAML syntax") from exc
    if not isinstance(cfg, dict):
        raise ValueError("pangea.yaml must contain a YAML mapping")
    return cfg


def _validate_yaml_secret_sets(raw, label: str) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{label} must be a list of secret set names")
    if len(raw) > 8:
        raise ValueError(f"{label} may contain at most 8 secret set names")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not SECRET_SET_NAME_RE.fullmatch(item):
            raise ValueError(
                f"{label} entries must be 2-63 lowercase letters, digits, or hyphens starting with a letter"
            )
        if item in seen:
            raise ValueError(f"{label} contains duplicate secret set name {item!r}")
        seen.add(item)
        cleaned.append(item)
    return cleaned


def _extract_preview_defaults(cfg: dict | None) -> dict:
    if not isinstance(cfg, dict) or cfg.get("template") != HTTP:
        return {}
    out: dict = {}
    if "dockerfile" in cfg and cfg["dockerfile"] is not None:
        if not isinstance(cfg["dockerfile"], str) or not cfg["dockerfile"].strip():
            raise ValueError("pangea.yaml dockerfile must be a non-empty string")
        out["top_dockerfile"] = validate_dockerfile_relpath(cfg["dockerfile"])
    if "secret_sets" in cfg and cfg["secret_sets"] is not None:
        out["top_secret_sets"] = _validate_yaml_secret_sets(cfg["secret_sets"], "pangea.yaml secret_sets")
    preview = cfg.get("preview")
    if preview is None:
        return out
    if not isinstance(preview, dict):
        raise ValueError("pangea.yaml preview section must be a mapping")
    unknown = set(preview) - PREVIEW_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Unsupported key(s) in pangea.yaml preview section: {', '.join(sorted(unknown))}")

    for str_key in ("base_name", "name_template", "dockerfile", "idle_pool", "alias"):
        if str_key in preview and preview[str_key] is not None:
            val = preview[str_key]
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"pangea.yaml preview.{str_key} must be a non-empty string")
            out[str_key] = validate_dockerfile_relpath(val) if str_key == "dockerfile" else val

    if "domains" in preview and preview["domains"] is not None:
        doms = preview["domains"]
        if not isinstance(doms, list) or any(not isinstance(d, str) or not d.strip() for d in doms):
            raise ValueError("pangea.yaml preview.domains must be a list of non-empty hostname templates")
        out["domains"] = list(doms)

    if "github_repository_id" in preview and preview["github_repository_id"] is not None:
        repo_id = preview["github_repository_id"]
        if type(repo_id) is not int or repo_id <= 0:
            raise ValueError("pangea.yaml preview.github_repository_id must be a positive integer")
        out["github_repository_id"] = repo_id

    if "no_alias" in preview and preview["no_alias"] is not None:
        if type(preview["no_alias"]) is not bool:
            raise ValueError("pangea.yaml preview.no_alias must be a boolean")
        out["no_alias"] = preview["no_alias"]

    if "ttl_stopped_seconds" in preview and preview["ttl_stopped_seconds"] is not None:
        ttl = preview["ttl_stopped_seconds"]
        if type(ttl) is not int:
            raise ValueError("pangea.yaml preview.ttl_stopped_seconds must be an integer")
        out["ttl_stopped_seconds"] = ttl

    if "wait_seconds" in preview and preview["wait_seconds"] is not None:
        wait_val = preview["wait_seconds"]
        if type(wait_val) is not int or not (0 <= wait_val <= 3600):
            raise ValueError("pangea.yaml preview.wait_seconds must be an integer between 0 and 3600")
        out["wait_seconds"] = wait_val

    if "secret_sets" in preview and preview["secret_sets"] is not None:
        out["secret_sets"] = _validate_yaml_secret_sets(preview["secret_sets"], "pangea.yaml preview.secret_sets")

    if "http" in preview and preview["http"] is not None:
        p_http = preview["http"]
        if not isinstance(p_http, dict):
            raise ValueError("pangea.yaml preview.http must be a mapping")
        if p_http.get("storage_class") is not None or p_http.get("litestream") is not None:
            raise ValueError("Preview environments use persistent_data=false and cannot enable storage_class or litestream")
        extra_http = set(p_http) - PREVIEW_HTTP_ALLOWED_KEYS
        if extra_http:
            raise ValueError(f"Unsupported key(s) in pangea.yaml preview.http: {', '.join(sorted(extra_http))}")
        out["http"] = dict(p_http)

    return out


def _merge_preview_base_http(base_http: dict | None, preview_http: dict | None) -> dict | None:
    if base_http is None and preview_http is None:
        return None
    merged = dict(base_http) if isinstance(base_http, dict) else {}
    if isinstance(preview_http, dict):
        for k, v in preview_http.items():
            if k == "environment" and isinstance(v, dict):
                env_merged = dict(merged["environment"]) if isinstance(merged.get("environment"), dict) else {}
                env_merged.update(v)
                merged["environment"] = env_merged
            else:
                merged[k] = v
    return merged


def _load_base_context(client, *, directory: Path | None, clone_from: str | None) -> tuple[dict | None, dict | None]:
    if clone_from is not None:
        if not isinstance(clone_from, str) or not PROJECT_ID_RE.fullmatch(clone_from):
            raise ValueError("clone_from must be a valid project ID (prj_<32hex>)")
        bp = client.call("/v1/projects/" + clone_from)
        if bp.get("template") != HTTP:
            raise ValueError("clone_from project must use template dockerfile-http-v1")
        return bp, bp.get("http") if isinstance(bp.get("http"), dict) else None

    if directory is not None:
        yaml_path = directory / "pangea.yaml"
        if yaml_path.exists() and not yaml_path.is_symlink() and yaml_path.is_file():
            try:
                cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                cfg = None
            if isinstance(cfg, dict) and cfg.get("template") == HTTP:
                local_http = cfg.get("http") if isinstance(cfg.get("http"), dict) else None
                pid = cfg.get("project")
                if isinstance(pid, str) and PROJECT_ID_RE.fullmatch(pid):
                    try:
                        bp = client.call("/v1/projects/" + pid)
                        if isinstance(bp, dict) and bp.get("template") == HTTP:
                            remote_http = bp.get("http") if isinstance(bp.get("http"), dict) else local_http
                            return bp, remote_http
                    except ValueError:
                        pass
                return None, local_http
    return None, None


def _build_preview_http_config(
    base_http: dict | None,
    *,
    base: str,
    pr: int,
    http_port: int | None = None,
    health_path: str | None = None,
    rollout: str | None = None,
    cpu_m: int | None = None,
    memory_mib: int | None = None,
    scratch_mib: int | None = None,
    service_bindings: list[str] | tuple[str, ...] | None = None,
    env_overrides: dict[str, str] | None = None,
    ttl_stopped_seconds: int | None = None,
) -> dict:
    from .cli import http_config

    if (cpu_m is None) != (memory_mib is None):
        raise ValueError("Provide both cpu_m and memory_mib when overriding preview resources")
    source_http = dict(base_http) if isinstance(base_http, dict) else {}
    port = http_port if http_port is not None else int(source_http.get("port", 8080))
    health = health_path if health_path is not None else str(source_http.get("health_path", "/"))
    raw: dict = {
        "port": port,
        "health_path": health,
        "persistent_data": False,
    }
    if cpu_m is not None:
        raw["resources"] = {"cpu_m": cpu_m, "memory_mib": memory_mib}
    elif isinstance(source_http.get("resources"), dict):
        raw["resources"] = dict(source_http["resources"])
    chosen_scratch = scratch_mib if scratch_mib is not None else source_http.get("scratch_mib")
    if chosen_scratch is not None:
        raw["scratch_mib"] = chosen_scratch

    chosen_rollout = rollout if rollout is not None else source_http.get("rollout")
    if chosen_rollout is not None:
        raw["rollout"] = chosen_rollout

    if service_bindings is not None:
        bindings = list(service_bindings)
    else:
        bindings = [b for b in (source_http.get("service_bindings") or []) if b != "redis"]
    if bindings:
        raw["service_bindings"] = bindings

    if isinstance(source_http.get("processes"), dict) and source_http["processes"]:
        cleaned_procs = {}
        for pname, pspec in source_http["processes"].items():
            if isinstance(pspec, dict):
                proc_copy = dict(pspec)
                if "service_bindings" in proc_copy and isinstance(proc_copy["service_bindings"], list):
                    proc_copy["service_bindings"] = [b for b in proc_copy["service_bindings"] if b != "redis"]
                cleaned_procs[pname] = proc_copy
        if cleaned_procs:
            raw["processes"] = cleaned_procs

    env_map: dict[str, str] = {}
    if isinstance(source_http.get("environment"), dict):
        for k, v in source_http["environment"].items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ValueError("HTTP environment entries must be string key/value pairs")
            env_map[k] = expand_template(v, base=base, pr=pr)
    if env_overrides:
        for k, v in env_overrides.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ValueError("Environment overrides must be string key/value pairs")
            env_map[k] = expand_template(v, base=base, pr=pr)
    if "PANGEA_PREVIEW_PR" in env_map or len(env_map) < 32:
        env_map["PANGEA_PREVIEW_PR"] = str(pr)
    if env_map:
        raw["environment"] = env_map

    ttl = ttl_stopped_seconds if ttl_stopped_seconds is not None else source_http.get("purge_after_stopped_seconds")
    if ttl is not None:
        raw["purge_after_stopped_seconds"] = ttl

    return http_config(raw)


def _find_project_by_name(client, name: str, accessible_workspaces: list[str]) -> dict | None:
    listing = client.call("/v1/projects").get("projects")
    if not isinstance(listing, list) or any(not isinstance(p, dict) for p in listing):
        raise ValueError("Project listing is unconfirmed")
    matches = [
        p for p in listing
        if p.get("name") == name and p.get("workspace") in accessible_workspaces and p.get("state") != "deleted"
    ]
    if len(matches) > 1:
        raise ValueError(f"Multiple accessible projects share preview name {name!r}; pass an explicit --name")
    return matches[0] if matches else None


def wait_operation(
    client,
    op: dict,
    timeout_seconds: int,
    *,
    stream_logs: bool = False,
    err_stream=None,
) -> dict:
    deadline = time.monotonic() + max(0, timeout_seconds)
    current = op
    oid = current.get("id") if isinstance(current, dict) else None
    stream = (err_stream if err_stream is not None else sys.stderr) if stream_logs else None
    cursor = 0
    offsets = {"build": 0, "migration": 0, "health": 0}
    seen_migration = isinstance(current, dict) and current.get("phase") == "migration"
    health_header_written = False
    at_line_start = True

    def _drain_streams(*, final: bool = False) -> None:
        nonlocal cursor, seen_migration, health_header_written, at_line_start
        if stream is None or not isinstance(oid, str) or not oid:
            return
        try:
            ev_resp = client.call(f"/v1/operations/{oid}/events?after={cursor}")
        except (ValueError, KeyError, TypeError):
            ev_resp = None
        if isinstance(ev_resp, dict):
            events = ev_resp.get("events")
            if isinstance(events, list):
                for ev in events:
                    if not isinstance(ev, dict):
                        continue
                    ev_id = ev.get("id")
                    if type(ev_id) is int and ev_id > cursor:
                        cursor = ev_id
                    stage = str(ev.get("phase") or ev.get("stage") or ev.get("kind") or "").strip()
                    if stage == "migration":
                        seen_migration = True
                    msg = str(ev.get("message") or "").strip()
                    if stage or msg:
                        prefix = "" if at_line_start else "\n"
                        label = f"{stage}: {msg}" if (stage and msg) else (stage or msg)
                        stream.write(f"{prefix}[pangea] {label}\n")
                        at_line_start = True
                        stream.flush()
            next_cur = ev_resp.get("next_cursor")
            if type(next_cur) is int and next_cur > cursor:
                cursor = next_cur

        op_kind = current.get("kind") if isinstance(current, dict) else None
        if op_kind in (None, "deploy"):
            stages = ["build"]
            if seen_migration or (isinstance(current, dict) and current.get("phase") == "migration"):
                stages.append("migration")
            if final and isinstance(current, dict) and current.get("status") in ("failed", "attention"):
                stages.append("health")
            max_pages = 128 if final else 32
            for stage in stages:
                for _ in range(max_pages):
                    try:
                        log_resp = client.call(f"/v1/operations/{oid}/logs?stage={stage}&offset={offsets[stage]}")
                    except (ValueError, KeyError, TypeError):
                        break
                    if not isinstance(log_resp, dict):
                        break
                    chunk = log_resp.get("text")
                    next_off = log_resp.get("next_offset")
                    if isinstance(chunk, str) and chunk:
                        if stage == "health" and not health_header_written:
                            prefix = "" if at_line_start else "\n"
                            stream.write(f"{prefix}[pangea] --- readiness failure logs ---\n")
                            health_header_written = True
                            at_line_start = True
                        stream.write(chunk)
                        at_line_start = chunk.endswith("\n")
                        stream.flush()
                    if type(next_off) is int and next_off > offsets[stage]:
                        offsets[stage] = next_off
                    else:
                        break
                    if not log_resp.get("truncated"):
                        break

    still_active = isinstance(current, dict) and current.get("status") in ("queued", "running")
    _drain_streams(final=not still_active)
    while still_active and time.monotonic() < deadline:
        _sleep(1.0)
        current = client.call("/v1/operations/" + current["id"])
        if isinstance(current, dict) and current.get("phase") == "migration":
            seen_migration = True
        still_active = isinstance(current, dict) and current.get("status") in ("queued", "running")
        _drain_streams(final=not still_active)
    return current


def _wait_active_operations(client, pid: str, timeout_seconds: int) -> None:
    deadline = time.monotonic() + max(0, timeout_seconds)
    while time.monotonic() < deadline:
        ops = client.call(f"/v1/projects/{pid}/operations?limit=5").get("operations") or []
        active = [o for o in ops if isinstance(o, dict) and o.get("status") in ("queued", "running")]
        if not active:
            return
        _sleep(1.0)


def _is_never_deployed_new(project: dict) -> bool:
    return (
        project.get("state") in ("new", "attention", "reconciled")
        and project.get("image") is None
        and project.get("generation") == 0
    )


def _ensure_running_preview(
    client,
    pid: str,
    project: dict,
    *,
    started: float,
    effective_wait: int,
    stream_logs: bool,
    err_stream,
) -> dict:
    deadline = started + max(15, effective_wait)
    while True:
        if project.get("state") != "stopped":
            return project
        try:
            resume_op = client.call(
                f"/v1/projects/{pid}/resume",
                "POST",
                {"generation": project["generation"]},
                uuid.uuid4().hex,
            )
            break
        except ValueError as exc:
            if _error_code(exc) in ("OPERATION_CONFLICT", "GENERATION_CONFLICT") and time.monotonic() < deadline:
                _sleep(2.0)
                _wait_active_operations(client, pid, max(5, int(deadline - time.monotonic())))
                project = client.call("/v1/projects/" + pid)
                continue
            raise
    resume_op = wait_operation(
        client,
        resume_op,
        max(10, effective_wait - int(time.monotonic() - started)),
        stream_logs=stream_logs,
        err_stream=err_stream,
    )
    if resume_op.get("status") != "succeeded":
        raise ValueError(f"Preview resume operation {resume_op.get('id')} ended with status {resume_op.get('status')!r}")
    return client.call("/v1/projects/" + pid)


def _stop_project_resiliently(
    client,
    project_id: str,
    current: dict,
    *,
    started: float,
    effective_wait: int,
    stream_logs: bool = False,
    err_stream=None,
) -> tuple[dict, dict | None]:
    deadline = started + max(15, effective_wait)
    stop_op = None
    while True:
        if current.get("state") == "stopped" or _is_never_deployed_new(current):
            return current, None
        try:
            stop_op = client.call(
                f"/v1/projects/{project_id}/stop",
                "POST",
                {"generation": current["generation"]},
                uuid.uuid4().hex,
            )
            break
        except ValueError as exc:
            if _error_code(exc) in ("OPERATION_CONFLICT", "GENERATION_CONFLICT") and time.monotonic() < deadline:
                _sleep(2.0)
                _wait_active_operations(client, project_id, max(5, int(deadline - time.monotonic())))
                current = client.call("/v1/projects/" + project_id)
                continue
            raise
    remaining = max(15, effective_wait - int(time.monotonic() - started))
    stop_op = wait_operation(client, stop_op, remaining, stream_logs=stream_logs, err_stream=err_stream)
    if stop_op.get("status") != "succeeded":
        err = stop_op.get("error")
        detail = f": {err}" if err else ""
        raise ValueError(f"Stop operation {stop_op.get('id')} ended with status {stop_op.get('status')!r}{detail}")
    return client.call("/v1/projects/" + project_id), stop_op


def _raise_if_provisioning_failed(pid: str, project: dict) -> None:
    """Fail fast when initial provisioning has reached a terminal failed state."""
    prov = project.get("provisioning") if isinstance(project, dict) else None
    if isinstance(prov, dict) and prov.get("status") == "failed":
        code = prov.get("error_code") or "PROVISIONING_FAILED"
        stage = prov.get("failure_stage")
        detail = f"{code} at {stage}" if stage else code
        raise ValueError(
            f"Initial project provisioning failed ({detail}) for {pid}; "
            "inspect `pangea status` and run `pangea retry-provision` before deploying."
        )


def submit_deploy_resiliently(
    client,
    pid: str,
    *,
    deploy_payload: dict,
    started: float,
    conflict_wait: int,
    stream_logs: bool = False,
    err_stream=None,
    prepare_attempt=None,
    on_conflict=None,
    reuse_key_fn=None,
    wait_for_provisioning: bool = False,
) -> dict:
    """Wait active operations, wake sleeping apps, and retry generation/operation conflicts cleanly."""
    _wait_active_operations(client, pid, max(15, conflict_wait - int(time.monotonic() - started)))
    project = client.call("/v1/projects/" + pid)
    _raise_if_provisioning_failed(pid, project)
    project = _ensure_running_preview(
        client,
        pid,
        project,
        started=started,
        effective_wait=conflict_wait,
        stream_logs=stream_logs,
        err_stream=err_stream,
    )
    deploy_body = {**deploy_payload, "generation": project["generation"]}
    deploy_deadline = started + max(15, conflict_wait)
    noted_provisioning = False
    while True:
        attempt_key = reuse_key_fn() if reuse_key_fn is not None else uuid.uuid4().hex
        if prepare_attempt is not None:
            prepare_attempt(project, deploy_body, attempt_key)
        try:
            return client.call(f"/v1/projects/{pid}/deploy", "POST", deploy_body, attempt_key)
        except ValueError as exc:
            err_code = _error_code(exc)
            if (
                (
                    err_code in ("OPERATION_CONFLICT", "GENERATION_CONFLICT", "PROJECT_STOPPED")
                    or (wait_for_provisioning and err_code == "PROJECT_PROVISIONING")
                )
                and time.monotonic() < deploy_deadline
            ):
                if on_conflict is not None:
                    on_conflict(attempt_key)
                if err_code == "PROJECT_PROVISIONING" and stream_logs and err_stream is not None and not noted_provisioning:
                    print("[pangea] provisioning: Waiting for initial project setup to finish...", file=err_stream, flush=True)
                    noted_provisioning = True
                _sleep(2.0)
                _wait_active_operations(client, pid, max(5, int(deploy_deadline - time.monotonic())))
                project = client.call("/v1/projects/" + pid)
                _raise_if_provisioning_failed(pid, project)
                project = _ensure_running_preview(
                    client,
                    pid,
                    project,
                    started=started,
                    effective_wait=conflict_wait,
                    stream_logs=stream_logs,
                    err_stream=err_stream,
                )
                deploy_body["generation"] = project["generation"]
                continue
            raise


def _extract_public_url(project: dict, view: dict | None) -> str | None:
    domains = project.get("domains")
    if isinstance(domains, list) and domains and isinstance(domains[0], str) and domains[0]:
        return "https://" + domains[0]
    alias_info = project.get("alias")
    if isinstance(alias_info, dict):
        if isinstance(alias_info.get("url"), str) and alias_info["url"]:
            return alias_info["url"]
        if isinstance(alias_info.get("hostname"), str) and alias_info["hostname"]:
            return "https://" + alias_info["hostname"]
    pub = (view or {}).get("publication") if isinstance(view, dict) else None
    if isinstance(pub, dict):
        return pub.get("open_url") or pub.get("assigned_url")
    return None


def _append_safe_file(raw_path: Path | str | None, env_var: str, content: str) -> None:
    chosen = Path(raw_path) if raw_path is not None else (Path(os.environ[env_var]) if os.environ.get(env_var) else None)
    if chosen is None:
        return
    if chosen.is_symlink():
        raise ValueError(f"{env_var} target must not be a symlink")
    if raw_path is None and not chosen.exists():
        return
    with chosen.open("a", encoding="utf-8") as stream:
        stream.write(content)


def _write_github_integration(
    *,
    action: str,
    pr: int | None,
    name: str,
    project_id: str | None,
    state: str,
    url: str | None = None,
    operation_id: str | None = None,
    noop: bool = False,
    summary_path: Path | str | None = None,
    github_output_path: Path | str | None = None,
) -> None:
    heading = f"### Pangea PR Preview (`#{pr}`)" if pr is not None else f"### Pangea Preview (`{name}`)"
    lines = [
        heading,
        f"- **Action:** `{action}`",
        f"- **Project:** `{name}`" + (f" (`{project_id}`)" if project_id else ""),
        f"- **State:** `{state}`" + (" *(no-op)*" if noop else ""),
    ]
    if url:
        lines.append(f"- **Preview URL:** {url}")
    if operation_id:
        lines.append(f"- **Operation:** `{operation_id}`")
    _append_safe_file(summary_path, "GITHUB_STEP_SUMMARY", "\n".join(lines) + "\n\n")

    kv = {
        "preview_name": name,
        "project_id": project_id or "",
        "preview_state": state,
        "preview_url": url or "",
        "operation_id": operation_id or "",
        "noop": "true" if noop else "false",
    }
    clean_lines = "".join(f"{k}={str(v).splitlines()[0] if v else ''}\n" for k, v in kv.items())
    _append_safe_file(github_output_path, "GITHUB_OUTPUT", clean_lines)


def delete_project(
    client,
    *,
    project_id: str | None = None,
    directory: Path = Path("."),
    stop_first: bool = True,
    confirm_data_loss: bool = False,
    retry: bool = False,
    wait_seconds: int = 900,
    stream_logs: bool = False,
    err_stream=None,
) -> dict:
    if project_id is None:
        yaml_path = directory / "pangea.yaml"
        if yaml_path.is_symlink() or not yaml_path.is_file():
            raise ValueError("Specify --project prj_... or run inside a directory with pangea.yaml")
        cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        project_id = cfg.get("project") if isinstance(cfg, dict) else None
    if not isinstance(project_id, str) or not PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError("Invalid project ID; expected prj_<32hex>")

    started = time.monotonic()
    try:
        current = client.call("/v1/projects/" + project_id)
    except ValueError as exc:
        if _error_code(exc) == "NOT_FOUND":
            return {"project_id": project_id, "state": "deleted", "noop": True}
        raise

    name = current.get("name") or project_id
    _wait_active_operations(client, project_id, max(15, wait_seconds - int(time.monotonic() - started)))
    current = client.call("/v1/projects/" + project_id)

    skip_stop = current.get("state") == "deleting" or (retry and current.get("state") == "attention")
    if not skip_stop and current.get("state") in ("new", "ready") and not _is_never_deployed_new(current):
        if not stop_first:
            raise ValueError("Project is still active; stop it first or allow automatic stop before deletion")
        try:
            current, _ = _stop_project_resiliently(
                client,
                project_id,
                current,
                started=started,
                effective_wait=wait_seconds,
                stream_logs=stream_logs,
                err_stream=err_stream,
            )
        except ValueError as exc:
            current = client.call("/v1/projects/" + project_id)
            if "LIFECYCLE_DRIFT" not in str(exc) or current.get("state") != "attention":
                raise

    purge_deadline = time.monotonic() + max(15, wait_seconds - int(time.monotonic() - started))
    deletion_resp = None
    query_items = []
    if confirm_data_loss:
        query_items.append("confirm_data_loss=true")
    if retry:
        query_items.append("retry=true")
    delete_path = f"/v1/projects/{project_id}" + (("?" + "&".join(query_items)) if query_items else "")
    while True:
        try:
            deletion_resp = client.call(
                delete_path,
                "DELETE",
                {"generation": current["generation"]} if isinstance(current.get("generation"), int) else None,
                uuid.uuid4().hex,
            )
            break
        except ValueError as exc:
            code = _error_code(exc)
            if code == "NOT_FOUND":
                return {"project_id": project_id, "name": name, "state": "deleted", "noop": True}
            if code in ("STOP_APP_FIRST", "OPERATION_ACTIVE", "OPERATION_CONFLICT", "GENERATION_CONFLICT") and time.monotonic() < purge_deadline:
                _sleep(1.0)
                current = client.call("/v1/projects/" + project_id)
                continue
            raise

    poll_deadline = max(started + max(0, wait_seconds), time.monotonic() + min(max(0, wait_seconds), 60))
    while deletion_resp.get("state") in ("queued", "deleting") and time.monotonic() < poll_deadline:
        _sleep(1.0)
        try:
            deletion_resp = client.call(f"/v1/projects/{project_id}/deletion")
        except ValueError as exc:
            if _error_code(exc) == "NOT_FOUND":
                return {"project_id": project_id, "name": name, "state": "deleted", "noop": False}
            raise

    if deletion_resp.get("state") in ("blocked", "attention"):
        hint = " Retry with retry=True / --retry if you are the workspace owner." if not retry else ""
        raise ValueError(
            f"Permanent deletion halted in state {deletion_resp.get('state')!r} "
            f"(code={deletion_resp.get('code')!r}).{hint}".strip()
        )
    return {
        "project_id": project_id,
        "name": deletion_resp.get("name") or name,
        "state": deletion_resp.get("state"),
        "noop": False,
    }


def preview_up(
    client,
    *,
    pr: int,
    directory: Path = Path("."),
    name: str | None = None,
    base_name: str | None = None,
    name_template: str | None = None,
    clone_from: str | None = None,
    dockerfile: str | None = None,
    http_port: int | None = None,
    health_path: str | None = None,
    rollout: str | None = None,
    cpu_m: int | None = None,
    memory_mib: int | None = None,
    scratch_mib: int | None = None,
    service_bindings: list[str] | tuple[str, ...] | None = None,
    idle_pool: str | None = None,
    domain_templates: list[str] | tuple[str, ...] = (),
    alias: str | None = None,
    disable_alias: bool | None = None,
    github_repository_id: int | None = None,
    env_overrides: dict[str, str] | None = None,
    secrets: dict[str, str] | None = None,
    secret_sets: list[str] | tuple[str, ...] | None = None,
    image: str | None = None,
    rebuild: bool = False,
    ttl_stopped_seconds: int | None = None,
    allow_lab: bool = False,
    wait_seconds: int | None = None,
    summary_path: Path | str | None = None,
    github_output_path: Path | str | None = None,
    stream_logs: bool = False,
    err_stream=None,
) -> dict:
    started = time.monotonic()
    raw_dir = directory.expanduser() if directory else None
    if image is None:
        if raw_dir is None or raw_dir.is_symlink() or not raw_dir.is_dir():
            raise ValueError("directory must be an existing non-symlink directory when building from source")
        resolved_dir: Path | None = raw_dir.resolve()
    else:
        resolved_dir = raw_dir.resolve() if (raw_dir is not None and not raw_dir.is_symlink() and raw_dir.is_dir()) else None

    if secrets:
        for k, v in secrets.items():
            if not isinstance(k, str) or not SECRET_NAME_RE.fullmatch(k) or not isinstance(v, str):
                raise ValueError(f"Invalid secret entry for {k!r}")

    repo_cfg = _load_repo_yaml(resolved_dir)
    preview_cfg = _extract_preview_defaults(repo_cfg)

    effective_base_name = base_name if base_name is not None else preview_cfg.get("base_name")
    effective_name_template = name_template if name_template is not None else preview_cfg.get("name_template", "{base}-pr-{pr}")
    raw_dockerfile = (
        dockerfile
        if dockerfile is not None
        else (preview_cfg.get("dockerfile") or preview_cfg.get("top_dockerfile") or "Dockerfile")
    )
    resolved_dockerfile = validate_dockerfile_relpath(raw_dockerfile)
    if image is None:
        assert resolved_dir is not None
        df_candidate = resolved_dir / resolved_dockerfile
        if df_candidate.is_symlink() or not df_candidate.is_file():
            raise ValueError(
                f"Dockerfile {resolved_dockerfile!r} was not found in {resolved_dir}; "
                "ensure the branch includes the base branch pangea.yaml/Dockerfile configuration"
            )
    effective_domains = list(domain_templates) if domain_templates else list(preview_cfg.get("domains") or ())
    effective_disable_alias = disable_alias if disable_alias is not None else bool(preview_cfg.get("no_alias", False))
    effective_alias = alias if alias is not None else preview_cfg.get("alias")
    effective_ttl = ttl_stopped_seconds if ttl_stopped_seconds is not None else preview_cfg.get("ttl_stopped_seconds")
    effective_wait = wait_seconds if wait_seconds is not None else preview_cfg.get("wait_seconds", 300)
    if secret_sets is not None:
        effective_secret_sets: list[str] | None = _validate_yaml_secret_sets(list(secret_sets), "secret_sets")
    elif "secret_sets" in preview_cfg:
        effective_secret_sets = list(preview_cfg["secret_sets"])
    elif "top_secret_sets" in preview_cfg:
        effective_secret_sets = list(preview_cfg["top_secret_sets"])
    else:
        effective_secret_sets = None

    me = client.call("/v1/me")
    scopes = me.get("scopes") if isinstance(me, dict) and isinstance(me.get("scopes"), list) else []
    if "deploy" not in scopes:
        raise ValueError("Permission denied: token does not have deploy scope")
    accessible = me.get("accessible_workspaces") if isinstance(me.get("accessible_workspaces"), list) else [me.get("workspace")]
    source_policy = me.get("source_profile") if isinstance(me, dict) and isinstance(me.get("source_profile"), dict) else None

    base_project, base_http = _load_base_context(client, directory=resolved_dir, clone_from=clone_from)
    merged_base_http = _merge_preview_base_http(base_http, preview_cfg.get("http"))
    preview_name, base_slug = resolve_preview_name(
        pr=pr,
        name=name,
        base_name=effective_base_name,
        name_template=effective_name_template,
        base_project=base_project,
        directory=resolved_dir,
    )

    existing = _find_project_by_name(client, preview_name, accessible)
    if existing is not None and existing.get("state") == "deleting":
        del_deadline = time.monotonic() + min(60, max(5, effective_wait))
        while existing is not None and existing.get("state") == "deleting" and time.monotonic() < del_deadline:
            _sleep(1.0)
            existing = _find_project_by_name(client, preview_name, accessible)

    created = False
    if existing is not None:
        if existing.get("template") != HTTP:
            raise ValueError(f"Existing project {preview_name!r} is not a dockerfile-http-v1 app")
        require_http_capability(me, allow_lab, action="deploy")
        project = client.call("/v1/projects/" + existing["id"])
    else:
        require_http_capability(me, allow_lab, action="create")
        http_cfg = _build_preview_http_config(
            merged_base_http,
            base=base_slug,
            pr=pr,
            http_port=http_port,
            health_path=health_path,
            rollout=rollout,
            cpu_m=cpu_m,
            memory_mib=memory_mib,
            scratch_mib=scratch_mib,
            service_bindings=service_bindings,
            env_overrides=env_overrides,
            ttl_stopped_seconds=effective_ttl,
        )
        chosen_pool = (
            idle_pool
            if idle_pool is not None
            else (
                preview_cfg.get("idle_pool")
                or (base_project.get("idle_pool") if isinstance(base_project, dict) else None)
            )
        )
        chosen_repo = (
            github_repository_id
            if github_repository_id is not None
            else (
                preview_cfg["github_repository_id"]
                if "github_repository_id" in preview_cfg
                else (base_project.get("github_repository_id") if isinstance(base_project, dict) else None)
            )
        )
        expanded_domains = [expand_template(d, base=base_slug, pr=pr) for d in effective_domains] if effective_domains else None
        create_body: dict = {
            "name": preview_name,
            "template": HTTP,
            "profile": "internal-small",
            "http": http_cfg,
            "is_preview": True,
        }
        if chosen_pool:
            create_body["idle_pool"] = chosen_pool
        if chosen_repo:
            create_body["github_repository_id"] = int(chosen_repo)
        if expanded_domains:
            create_body["domains"] = expanded_domains
        if effective_secret_sets:
            create_body["secret_sets"] = effective_secret_sets
        project = client.call("/v1/projects", "POST", create_body)
        created = True

    pid = project["id"]
    prov = project.get("provisioning")
    prov_deadline = time.monotonic() + min(120, max(15, effective_wait))
    retried_provision = False
    while isinstance(prov, dict) and prov.get("status") != "ready":
        if prov.get("status") == "failed":
            err_code = prov.get("error_code")
            if (
                not retried_provision
                and project.get("state") == "new"
                and project.get("generation") == 0
                and err_code in RETRYABLE_PROVISION_ERRORS
            ):
                retried_provision = True
                retry_body: dict = {
                    "name": project["name"],
                    "template": HTTP,
                    "profile": "internal-small",
                    "http": project["http"],
                    "is_preview": True,
                }
                if project.get("idle_pool"):
                    retry_body["idle_pool"] = project["idle_pool"]
                if project.get("github_repository_id") is not None:
                    retry_body["github_repository_id"] = project["github_repository_id"]
                if project.get("domains"):
                    retry_body["domains"] = project["domains"]
                if effective_secret_sets:
                    retry_body["secret_sets"] = effective_secret_sets
                project = client.call("/v1/projects", "POST", retry_body)
                prov = project.get("provisioning")
                continue
            raise ValueError(f"Preview provisioning failed ({err_code or 'PROVISIONING_FAILED'}) on {pid}")
        if time.monotonic() >= prov_deadline:
            raise ValueError(f"Timed out waiting for preview namespace provisioning on {pid} (status={prov.get('status')!r})")
        _sleep(1.0)
        project = client.call("/v1/projects/" + pid)
        prov = project.get("provisioning")

    _wait_active_operations(client, pid, max(15, effective_wait - int(time.monotonic() - started)))
    project = client.call("/v1/projects/" + pid)
    project = _ensure_running_preview(
        client,
        pid,
        project,
        started=started,
        effective_wait=effective_wait,
        stream_logs=stream_logs,
        err_stream=err_stream,
    )

    if effective_secret_sets is not None and not created:
        client.call(f"/v1/projects/{pid}/secret-sets", "PUT", {"secret_sets": effective_secret_sets})

    if secrets:
        client.call(f"/v1/projects/{pid}/secrets", "PUT", {"secrets": secrets})

    if not effective_disable_alias and not effective_domains and not project.get("domains"):
        from .self_aliases import validate_slug
        alias_wait_suffix = "" if (project.get("generation", 0) >= 1 and project.get("image")) else "?wait=false"
        if effective_alias is not None:
            resolved_alias = validate_slug(expand_template(effective_alias, base=base_slug, pr=pr))
            client.call(f"/v1/projects/{pid}/alias{alias_wait_suffix}", "PUT", {"slug": resolved_alias}, uuid.uuid4().hex)
        elif not project.get("alias"):
            try:
                inferred = validate_slug(preview_name)
            except Exception:
                inferred = None
            if inferred:
                try:
                    client.call(f"/v1/projects/{pid}/alias{alias_wait_suffix}", "PUT", {"slug": inferred}, uuid.uuid4().hex)
                except ValueError:
                    pass

    excluded_files: list[str] = []
    source_digest: str | None = None
    if image is not None:
        deploy_payload: dict = {"image": image}
    else:
        assert resolved_dir is not None
        archive_bytes, excluded_files = snapshot(
            resolved_dir,
            template=HTTP,
            dockerfile=resolved_dockerfile,
            policy=source_policy,
        )
        uploaded = client.call(f"/v1/projects/{pid}/sources", "PUT", archive_bytes)
        source_digest = uploaded["source"]
        deploy_payload = {"source": source_digest}
        if rebuild:
            deploy_payload["rebuild"] = True

    op = submit_deploy_resiliently(
        client,
        pid,
        deploy_payload=deploy_payload,
        started=started,
        conflict_wait=effective_wait,
        stream_logs=stream_logs,
        err_stream=err_stream,
        wait_for_provisioning=bool(effective_wait > 0),
    )
    remaining = max(0, effective_wait - int(time.monotonic() - started))
    if remaining > 0 or stream_logs:
        op = wait_operation(client, op, remaining, stream_logs=stream_logs, err_stream=err_stream)

    final_project = client.call("/v1/projects/" + pid)
    view = None
    try:
        view = client.call(f"/v1/projects/{pid}/view")
    except ValueError:
        pass
    preview_url = _extract_public_url(final_project, view)

    op_status = op.get("status")
    _write_github_integration(
        action="up",
        pr=pr,
        name=preview_name,
        project_id=pid,
        state=(op_status or "failed") if op_status != "succeeded" else "succeeded",
        url=preview_url,
        operation_id=op.get("id"),
        noop=False,
        summary_path=summary_path,
        github_output_path=github_output_path,
    )
    if op_status != "succeeded":
        err_detail = op.get("error")
        err_part = f": {err_detail}" if err_detail else ""
        if op_status in ("queued", "running"):
            raise ValueError(
                f"Preview deploy operation {op.get('id')} timed out with status {op_status!r}{err_part}"
            )
        raise ValueError(
            f"Preview deploy operation {op.get('id')} failed with status {op_status!r}{err_part}"
        )

    return {
        "pr": pr,
        "name": preview_name,
        "project_id": pid,
        "created": created,
        "url": preview_url,
        "source": source_digest,
        "excluded_files": excluded_files,
        "operation": op,
        "status": op_status,
    }


def preview_down(
    client,
    *,
    pr: int,
    directory: Path = Path("."),
    name: str | None = None,
    base_name: str | None = None,
    name_template: str | None = None,
    clone_from: str | None = None,
    stop_only: bool = False,
    retry: bool = False,
    wait_seconds: int | None = None,
    summary_path: Path | str | None = None,
    github_output_path: Path | str | None = None,
    stream_logs: bool = False,
    err_stream=None,
) -> dict:
    me = client.call("/v1/me")
    scopes = me.get("scopes") if isinstance(me, dict) and isinstance(me.get("scopes"), list) else []
    if "deploy" not in scopes:
        raise ValueError("Permission denied: token does not have deploy scope")
    accessible = me.get("accessible_workspaces") if isinstance(me.get("accessible_workspaces"), list) else [me.get("workspace")]

    raw_dir = directory.expanduser() if directory else None
    resolved_dir = raw_dir.resolve() if (raw_dir is not None and not raw_dir.is_symlink() and raw_dir.is_dir()) else None
    repo_cfg = _load_repo_yaml(resolved_dir)
    preview_cfg = _extract_preview_defaults(repo_cfg)
    effective_base_name = base_name if base_name is not None else preview_cfg.get("base_name")
    effective_name_template = name_template if name_template is not None else preview_cfg.get("name_template", "{base}-pr-{pr}")
    effective_wait = wait_seconds if wait_seconds is not None else preview_cfg.get("wait_seconds", 900)

    base_project, _ = _load_base_context(client, directory=resolved_dir, clone_from=clone_from)
    preview_name, _ = resolve_preview_name(
        pr=pr,
        name=name,
        base_name=effective_base_name,
        name_template=effective_name_template,
        base_project=base_project,
        directory=resolved_dir,
    )

    existing = _find_project_by_name(client, preview_name, accessible)
    if existing is None:
        _write_github_integration(
            action="down",
            pr=pr,
            name=preview_name,
            project_id=None,
            state="absent",
            noop=True,
            summary_path=summary_path,
            github_output_path=github_output_path,
        )
        return {"pr": pr, "name": preview_name, "project_id": None, "state": "absent", "noop": True}

    pid = existing["id"]
    if stop_only:
        started = time.monotonic()
        _wait_active_operations(client, pid, max(15, effective_wait))
        current = client.call("/v1/projects/" + pid)
        current, stop_op = _stop_project_resiliently(
            client,
            pid,
            current,
            started=started,
            effective_wait=effective_wait,
            stream_logs=stream_logs,
            err_stream=err_stream,
        )
        if stop_op is None:
            resolved_state = "stopped" if current.get("state") == "stopped" else (current.get("state") or "stopped")
            _write_github_integration(
                action="stop",
                pr=pr,
                name=preview_name,
                project_id=pid,
                state=resolved_state,
                noop=True,
                summary_path=summary_path,
                github_output_path=github_output_path,
            )
            return {"pr": pr, "name": preview_name, "project_id": pid, "state": resolved_state, "noop": True}
        _write_github_integration(
            action="stop",
            pr=pr,
            name=preview_name,
            project_id=pid,
            state="stopped",
            operation_id=stop_op.get("id"),
            noop=False,
            summary_path=summary_path,
            github_output_path=github_output_path,
        )
        return {
            "pr": pr,
            "name": preview_name,
            "project_id": pid,
            "state": "stopped",
            "operation": stop_op,
            "noop": False,
        }

    deleted = delete_project(
        client,
        project_id=pid,
        stop_first=True,
        retry=retry,
        wait_seconds=effective_wait,
        stream_logs=stream_logs,
        err_stream=err_stream,
    )
    _write_github_integration(
        action="down",
        pr=pr,
        name=preview_name,
        project_id=pid,
        state=deleted.get("state") or "deleted",
        noop=bool(deleted.get("noop")),
        summary_path=summary_path,
        github_output_path=github_output_path,
    )
    return {
        "pr": pr,
        "name": preview_name,
        "project_id": pid,
        "state": deleted.get("state"),
        "noop": bool(deleted.get("noop")),
    }
