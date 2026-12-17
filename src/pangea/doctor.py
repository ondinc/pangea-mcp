"""Offline packaging preflight validator (`pangea doctor` & `pangea_check_directory`).

Validates `Dockerfile`, `pangea.yaml`, source snapshot bounds, and common gVisor
read-only rootfs / non-root `1000:1000` runtime traps locally with zero network
calls and without echoing any secret values.
"""
import os
from pathlib import Path
import re
import subprocess

import yaml

from .generic_http import validate_config
from .source import _has_symlink_ancestor, snapshot, validate_dockerfile_relpath
from .store import Fault
from .templates import DEFAULT, HTTP, TEMPLATES

SECRET_KEY_HINT_RE = re.compile(
    r"(?:SECRET|API_KEY|APIKEY|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY|CLIENT_SECRET|WEBHOOK_SECRET|DATABASE_URL|REDIS_URL)",
    re.IGNORECASE,
)
PORT_ENV_REF_RE = re.compile(r"(?:\$\{?PORT\}?\b|\bprocess\.env\.PORT\b|\bos\.environ(?:\.get)?\s*[\[(]\s*['\"]PORT['\"]|\bENV\[['\"]PORT['\"]\])")
READONLY_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])(?:/var/log|/var/cache|/var/run|/etc/nginx/conf\.d|/run/nginx)(?:/|\b)")
SKIP_SCAN_DIRS = frozenset({".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", ".next", "dist", "build"})
EMBEDDED_PG_FROM_RE = re.compile(r"(?:^|/)(?:timescaledb|pgvector|postgres)(?:$|[:@])", re.IGNORECASE)
EMBEDDED_PG_DAEMON_RE = re.compile(r"(?:\b(?:initdb|pg_ctl|pg_createcluster|postgres\s+-D)\b|/etc/init\.d/postgresql\b)")
EMBEDDED_PG_APT_APK_RE = re.compile(r"\b(?:apt-get\s+install|apt\s+install|apk\s+add)\b([^\n]+)")
EMBEDDED_PG_SERVER_PKG_RE = re.compile(r"(?<![A-Za-z0-9_.-])postgresql(?:-[0-9]+)?(?:-contrib)?(?![A-Za-z0-9_.-])")
EMBEDDED_REDIS_FROM_RE = re.compile(r"(?:^|/)(?:redis|valkey)(?:$|[:@])", re.IGNORECASE)
EMBEDDED_REDIS_DAEMON_RE = re.compile(r"(?:\b(?:redis-server|valkey-server)\b|/etc/init\.d/redis-server\b)")
EMBEDDED_REDIS_PKG_RE = re.compile(r"(?<![A-Za-z0-9_.-])redis(?:-server)?(?![A-Za-z0-9_.-])")


def _dockerfile_has_embedded_postgres(stages: list[dict], df_text: str) -> bool:
    for stage in stages:
        base = stage["from"].split()[0]
        if EMBEDDED_PG_FROM_RE.search(base):
            return True
    if EMBEDDED_PG_DAEMON_RE.search(df_text):
        return True
    for m in EMBEDDED_PG_APT_APK_RE.finditer(df_text):
        segment = m.group(1)
        if EMBEDDED_PG_SERVER_PKG_RE.search(segment):
            return True
    return False


def _dockerfile_has_embedded_redis(stages: list[dict], df_text: str) -> bool:
    for stage in stages:
        base = stage["from"].split()[0]
        if EMBEDDED_REDIS_FROM_RE.search(base):
            return True
    if EMBEDDED_REDIS_DAEMON_RE.search(df_text):
        return True
    for m in EMBEDDED_PG_APT_APK_RE.finditer(df_text):
        segment = m.group(1)
        if EMBEDDED_REDIS_PKG_RE.search(segment):
            return True
    return False


def _parse_dockerfile(text: str) -> list[dict]:
    """Parse logical Dockerfile instructions grouped by stage."""
    logical_lines: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line = 1
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not buf:
            if not stripped or stripped.startswith("#"):
                continue
            start_line = idx
        else:
            if stripped.startswith("#"):
                continue
        if raw.rstrip().endswith("\\"):
            buf.append(raw.rstrip()[:-1].rstrip() + " ")
            continue
        buf.append(raw)
        combined = "".join(buf).strip()
        buf.clear()
        if combined:
            logical_lines.append((start_line, combined))
    if buf:
        combined = "".join(buf).strip()
        if combined:
            logical_lines.append((start_line, combined))

    stages: list[dict] = []
    current: dict | None = None
    for lineno, line in logical_lines:
        parts = line.split(None, 1)
        if not parts:
            continue
        instr = parts[0].upper()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if instr == "FROM":
            current = {
                "from": arg,
                "line": lineno,
                "instructions": [("FROM", arg, lineno)],
            }
            stages.append(current)
        elif current is not None:
            current["instructions"].append((instr, arg, lineno))
    return stages


def _extract_expose_ports(arg: str) -> tuple[list[int], bool]:
    ports: list[int] = []
    uses_port_var = False
    for token in arg.split():
        if "$PORT" in token or "${PORT}" in token:
            uses_port_var = True
            continue
        if "$" in token:
            continue
        base = token.split("/", 1)[0]
        if base.isdigit():
            ports.append(int(base))
    return ports, uses_port_var


def _scan_repo_traps(root: Path) -> dict:
    sqlite_files: list[str] = []
    dotenv_files: list[str] = []
    prisma_relative_sqlite = False
    prisma_any_sqlite = False
    has_dockerignore_dotenv = False

    for ignore_name in (".pangeaignore", ".dockerignore"):
        ignore_file = root / ignore_name
        if ignore_file.is_file() and not ignore_file.is_symlink():
            try:
                di_lines = [ln.strip() for ln in ignore_file.read_text(errors="replace").splitlines()]
                has_dockerignore_dotenv = any(
                    ln in (".env", ".env*", "**/.env", "**/.env*", "*") for ln in di_lines
                )
            except OSError:
                pass
            break

    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in SKIP_SCAN_DIRS and not (Path(dirpath) / d).is_symlink()
        ]
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            scanned += 1
            if scanned > 5000:
                break
            rel_path = (rel_dir / fname).as_posix() if rel_dir != Path(".") else fname
            if fname == ".env" or (fname.startswith(".env.") and fname != ".env.example"):
                dotenv_files.append(rel_path)
            if fname.endswith((".sqlite", ".sqlite3", ".db")):
                sqlite_files.append(rel_path)
            if fname == "schema.prisma":
                fpath = Path(dirpath) / fname
                if fpath.is_file() and not fpath.is_symlink() and fpath.stat().st_size <= 262_144:
                    try:
                        content = fpath.read_text(errors="replace")
                        if re.search(r'provider\s*=\s*"sqlite"', content):
                            prisma_any_sqlite = True
                            if re.search(r'file:\s*\./', content) or (
                                "file:" in content and "file:/data/" not in content
                            ):
                                prisma_relative_sqlite = True
                    except OSError:
                        pass
        if scanned > 5000:
            break

    return {
        "sqlite_files": sqlite_files,
        "dotenv_files": dotenv_files,
        "prisma_any_sqlite": prisma_any_sqlite,
        "prisma_relative_sqlite": prisma_relative_sqlite,
        "has_dockerignore_dotenv": has_dockerignore_dotenv,
    }


def _check_secret_like_env_keys(env_dict: dict, source_label: str, errors: list[dict], recommendations: list[str]):
    flagged = sorted(
        k for k in env_dict
        if isinstance(k, str) and SECRET_KEY_HINT_RE.search(k)
    )
    if flagged:
        joined = ", ".join(flagged)
        errors.append({
            "code": "PLAINTEXT_SECRET_IN_ENVIRONMENT",
            "message": (
                f"Secret-looking key(s) ({joined}) found in plaintext {source_label}. "
                "Remove them from http.environment and store secrets encrypted via `pangea secrets set` or `pangea_set_secrets`."
            ),
        })
        recommendations.append(
            f"Move {joined} out of pangea.yaml http.environment and configure them with `pangea secrets set` (CLI) or `pangea_set_secrets` (MCP)."
        )


def check_directory(
    directory: Path,
    http_override: dict | None = None,
    *,
    dockerfile: str | None = None,
    include_snapshot: bool = True,
) -> dict:
    errors: list[dict] = []
    warnings: list[dict] = []
    recommendations: list[str] = []

    raw_path = Path(directory).expanduser()
    if not raw_path.exists():
        return {
            "ok": False,
            "directory": str(raw_path),
            "errors": [{"code": "DIRECTORY_NOT_FOUND", "message": f"Directory does not exist: {raw_path}"}],
            "warnings": [],
            "archive_bytes": None,
            "excluded_files": [],
            "recommendations": ["Pass an existing application root directory containing a Dockerfile."],
        }
    if raw_path.is_symlink() or not raw_path.is_dir():
        return {
            "ok": False,
            "directory": str(raw_path),
            "errors": [{"code": "INVALID_DIRECTORY", "message": "Target path must be a real directory, not a file or symlink"}],
            "warnings": [],
            "archive_bytes": None,
            "excluded_files": [],
            "recommendations": ["Point `pangea doctor` at the application repository root directory."],
        }

    root = raw_path.resolve()
    template = HTTP
    effective_port = 8080
    persistent_data = False
    explicit_port_configured = False
    yaml_dockerfile: str | None = None

    cfg_path = root / "pangea.yaml"
    if cfg_path.is_symlink():
        errors.append({
            "code": "INVALID_PANGEA_YAML",
            "message": "pangea.yaml must be a regular file, not a symlink",
        })
    elif cfg_path.exists():
        if not cfg_path.is_file():
            errors.append({
                "code": "INVALID_PANGEA_YAML",
                "message": "pangea.yaml must be a regular file",
            })
        else:
            try:
                parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, yaml.YAMLError):
                parsed = None
                errors.append({
                    "code": "INVALID_PANGEA_YAML",
                    "message": "pangea.yaml contains invalid YAML syntax",
                })
            else:
                if not isinstance(parsed, dict):
                    errors.append({
                        "code": "INVALID_PANGEA_YAML",
                        "message": "pangea.yaml must contain a YAML mapping",
                    })
                else:
                    tmpl = parsed.get("template")
                    is_preview_only = tmpl == HTTP and "project" not in parsed
                    if is_preview_only:
                        allowed_preview_top = {"version", "template", "profile", "dockerfile", "secret_sets", "http", "preview"}
                        valid_top = (
                            bool(set(parsed) <= allowed_preview_top)
                            and ("version" not in parsed or parsed.get("version") == 1)
                            and ("profile" not in parsed or parsed.get("profile") == "internal-small")
                        )
                    else:
                        required_fields = {"version", "endpoint", "workspace", "project", "template", "profile"}
                        if tmpl == HTTP:
                            required_fields.add("http")
                        optional_fields = {"dockerfile", "secret_sets", "preview"} if tmpl == HTTP else set()
                        valid_top = (
                            required_fields <= set(parsed) <= (required_fields | optional_fields)
                            and parsed.get("version") == 1
                            and tmpl in TEMPLATES
                            and parsed.get("profile") == "internal-small"
                            and isinstance(parsed.get("endpoint"), str)
                            and bool(parsed["endpoint"].strip())
                            and isinstance(parsed.get("project"), str)
                            and bool(re.fullmatch(r"prj_[0-9a-f]{32}", parsed["project"]))
                            and isinstance(parsed.get("workspace"), str)
                            and bool(re.fullmatch(r"ws_[0-9a-f]{32}", parsed["workspace"]))
                        )
                    if "dockerfile" in parsed and (not isinstance(parsed.get("dockerfile"), str) or not parsed["dockerfile"].strip()):
                        valid_top = False
                    if "preview" in parsed and not isinstance(parsed.get("preview"), dict):
                        valid_top = False
                    if "secret_sets" in parsed:
                        try:
                            from .previews import _validate_yaml_secret_sets
                            if parsed["secret_sets"] is not None:
                                _validate_yaml_secret_sets(parsed["secret_sets"], "pangea.yaml secret_sets")
                        except ValueError as exc:
                            errors.append({"code": "INVALID_PANGEA_YAML", "message": str(exc)})
                    if not valid_top:
                        errors.append({
                            "code": "INVALID_PANGEA_YAML",
                            "message": "pangea.yaml has unsupported or missing top-level fields",
                        })
                    else:
                        template = tmpl
                        if isinstance(parsed.get("dockerfile"), str):
                            yaml_dockerfile = parsed["dockerfile"]
                        preview_sec = parsed.get("preview")
                        if isinstance(preview_sec, dict):
                            if "dockerfile" in preview_sec:
                                if not isinstance(preview_sec.get("dockerfile"), str) or not preview_sec["dockerfile"].strip():
                                    errors.append({
                                        "code": "INVALID_PANGEA_YAML",
                                        "message": "pangea.yaml preview.dockerfile must be a non-empty string",
                                    })
                                elif yaml_dockerfile is None:
                                    yaml_dockerfile = preview_sec["dockerfile"]
                            if "secret_sets" in preview_sec and preview_sec["secret_sets"] is not None:
                                try:
                                    from .previews import _validate_yaml_secret_sets
                                    _validate_yaml_secret_sets(preview_sec["secret_sets"], "pangea.yaml preview.secret_sets")
                                except ValueError as exc:
                                    errors.append({"code": "INVALID_PANGEA_YAML", "message": str(exc)})
                            prev_http = preview_sec.get("http")
                            if isinstance(prev_http, dict):
                                if isinstance(prev_http.get("environment"), dict):
                                    _check_secret_like_env_keys(
                                        prev_http["environment"],
                                        "pangea.yaml preview.http.environment",
                                        errors,
                                        recommendations,
                                    )
                                if "http" not in parsed and type(prev_http.get("port")) is int:
                                    effective_port = prev_http["port"]
                                    explicit_port_configured = True
                                    if effective_port < 1024:
                                        errors.append({
                                            "code": "PRIVILEGED_PORT",
                                            "message": f"pangea.yaml preview.http.port ({effective_port}) is privileged (< 1024); use 1024..65535 (default 8080)",
                                        })
                    if tmpl == HTTP and (not is_preview_only or "http" in parsed):
                        raw_http = parsed.get("http")
                        if not isinstance(raw_http, dict):
                            errors.append({
                                "code": "INVALID_HTTP_CONFIG",
                                "message": "pangea.yaml http section must be a mapping",
                            })
                        else:
                            port_val = raw_http.get("port")
                            if type(port_val) is int:
                                effective_port = port_val
                                explicit_port_configured = True
                                if port_val < 1024:
                                    errors.append({
                                        "code": "PRIVILEGED_PORT",
                                        "message": f"pangea.yaml http.port ({port_val}) is privileged (< 1024); use 1024..65535 (default 8080)",
                                    })
                            if isinstance(raw_http.get("persistent_data"), bool):
                                persistent_data = raw_http["persistent_data"]
                            env_map = raw_http.get("environment")
                            if isinstance(env_map, dict):
                                _check_secret_like_env_keys(env_map, "pangea.yaml http.environment", errors, recommendations)
                            try:
                                normalized = validate_config(raw_http)
                                effective_port = normalized["port"]
                                persistent_data = normalized["persistent_data"]
                            except Fault as exc:
                                if not any(e["code"] == "PRIVILEGED_PORT" for e in errors):
                                    errors.append({
                                        "code": exc.code,
                                        "message": f"Invalid http configuration in pangea.yaml: {exc.message}",
                                    })

    if http_override is not None:
        if not isinstance(http_override, dict):
            errors.append({"code": "INVALID_HTTP_CONFIG", "message": "http_override must be a mapping"})
        else:
            override_port = http_override.get("port")
            if type(override_port) is int:
                effective_port = override_port
                explicit_port_configured = True
                if override_port < 1024:
                    errors.append({
                        "code": "PRIVILEGED_PORT",
                        "message": f"HTTP port ({override_port}) is privileged (< 1024); use 1024..65535 (default 8080)",
                    })
            if isinstance(http_override.get("persistent_data"), bool):
                persistent_data = http_override["persistent_data"]
            if isinstance(http_override.get("environment"), dict):
                _check_secret_like_env_keys(http_override["environment"], "http.environment", errors, recommendations)
            merged_http = {"port": effective_port, "health_path": "/", "persistent_data": persistent_data, **http_override}
            try:
                normalized = validate_config(merged_http)
                effective_port = normalized["port"]
                persistent_data = normalized["persistent_data"]
            except Fault as exc:
                if not any(e["code"] == "PRIVILEGED_PORT" for e in errors):
                    errors.append({"code": exc.code, "message": exc.message})

    chosen_dockerfile = dockerfile if dockerfile is not None else (yaml_dockerfile if yaml_dockerfile is not None else "Dockerfile")
    dockerfile_relpath_valid = False
    dockerfile_present_valid = False
    if template == HTTP:
        try:
            chosen_dockerfile = validate_dockerfile_relpath(chosen_dockerfile)
            dockerfile_relpath_valid = True
        except ValueError as exc:
            errors.append({
                "code": "INVALID_DOCKERFILE_PATH",
                "message": str(exc),
            })

        if dockerfile_relpath_valid:
            dockerfile_path = root / chosen_dockerfile
            is_sym = dockerfile_path.is_symlink() or _has_symlink_ancestor(dockerfile_path, root)
            if not is_sym:
                try:
                    dockerfile_path.resolve().relative_to(root)
                except ValueError:
                    is_sym = True
            if is_sym:
                errors.append({
                    "code": "SYMLINK_DOCKERFILE",
                    "message": f"{chosen_dockerfile} must be a regular file inside the repository root, not a symlink",
                })
            elif not dockerfile_path.exists() or not dockerfile_path.is_file():
                errors.append({
                    "code": "MISSING_DOCKERFILE",
                    "message": (
                        "Dockerfile is required at the application root directory"
                        if chosen_dockerfile == "Dockerfile"
                        else f"Dockerfile not found at {chosen_dockerfile!r}"
                    ),
                })
                recommendations.append(
                    f"Create a regular Dockerfile at {chosen_dockerfile} that listens on 0.0.0.0:$PORT (default 8080)."
                )
            else:
                dockerfile_present_valid = True
                df_text = dockerfile_path.read_text(encoding="utf-8", errors="replace")
                stages = _parse_dockerfile(df_text)
                if not stages:
                    errors.append({
                        "code": "INVALID_DOCKERFILE",
                        "message": "Dockerfile must contain at least one valid FROM instruction",
                    })
                else:
                    final_stage = stages[-1]
                    final_from = final_stage["from"].split()[0].lower()
                    expose_ports: list[int] = []
                    expose_uses_port_env = False
                    last_user: str | None = None
                    volumes: list[str] = []
                    copy_dot_used = False
                    runtime_port_env_ref = False
                    readonly_hits: set[str] = set()
                    etc_copies: list[tuple[int, str]] = []
                    run_lines: list[tuple[int, str]] = []

                    for instr, arg, lineno in final_stage["instructions"]:
                        if instr == "EXPOSE":
                            pts, uses_var = _extract_expose_ports(arg)
                            expose_ports.extend(pts)
                            expose_uses_port_env = expose_uses_port_env or uses_var
                        elif instr == "USER":
                            last_user = arg.split()[0] if arg.split() else ""
                        elif instr == "VOLUME":
                            cleaned = arg.strip().strip("[]").replace('"', "").replace("'", "")
                            for tok in re.split(r"[\s,]+", cleaned):
                                if tok:
                                    volumes.append(tok)
                        elif instr in ("COPY", "ADD"):
                            flags = [t for t in arg.split() if t.startswith("--")]
                            tokens = [t for t in arg.split() if not t.startswith("--")]
                            if len(tokens) >= 2:
                                if tokens[0] in (".", "./"):
                                    copy_dot_used = True
                                dest = tokens[-1].strip().strip('[]"')
                                has_chmod_flag = any(f.startswith("--chmod=") for f in flags)
                                has_nonroot_chown = any(
                                    f.startswith("--chown=") and ("1000" in f or "nonroot" in f)
                                    for f in flags
                                )
                                if (
                                    dest.startswith(("/etc/", "/usr/local/etc/"))
                                    and not has_chmod_flag
                                    and not has_nonroot_chown
                                ):
                                    etc_copies.append((lineno, dest))
                        elif instr == "RUN":
                            run_lines.append((lineno, arg))
                        if instr in ("CMD", "ENTRYPOINT", "ENV", "EXPOSE") and PORT_ENV_REF_RE.search(arg):
                            runtime_port_env_ref = True
                        if instr in ("CMD", "ENTRYPOINT", "RUN"):
                            for m in READONLY_PATH_RE.findall(arg):
                                if "/tmp" not in arg:
                                    readonly_hits.add(m)

                    unprotected_etc = []
                    for copy_line, dest in etc_copies:
                        dest_norm = dest.rstrip("/")
                        parent_dir = dest_norm.rsplit("/", 1)[0] or "/"
                        handled = any(
                            run_line > copy_line
                            and "chmod" in run_arg
                            and (
                                dest_norm in run_arg
                                or (parent_dir != "/etc" and parent_dir in run_arg)
                            )
                            for run_line, run_arg in run_lines
                        )
                        if not handled:
                            unprotected_etc.append(dest)
                    if unprotected_etc:
                        dest_str = ", ".join(dict.fromkeys(unprotected_etc))
                        warnings.append({
                            "code": "NONROOT_CONFIG_COPY_PERMISSIONS",
                            "message": (
                                f"Dockerfile copies into {dest_str} without `--chmod=` or an explicit `chmod` step. "
                                "Under restrictive build umasks (e.g. 077), root-owned config files become unreadable by Pangea's non-root `1000:1000` runtime."
                            ),
                        })
                        recommendations.append(
                            f"Use `COPY --chmod=644 ...` or run `chmod 644` on {dest_str} so uid 1000:gid 1000 can always read it."
                        )

                    priv_exposed = sorted({p for p in expose_ports if p < 1024})
                    if priv_exposed:
                        errors.append({
                            "code": "PRIVILEGED_PORT",
                            "message": (
                                f"Dockerfile EXPOSE specifies privileged port(s) {priv_exposed} (< 1024). "
                                "Pangea runs containers as non-root uid=1000:gid=1000 with capabilities dropped; bind >= 1024 (e.g. 8080)."
                            ),
                        })
                        recommendations.append("Update your server config and Dockerfile EXPOSE to use port 8080 (or $PORT) >= 1024.")

                    unpriv_exposed = sorted({p for p in expose_ports if p >= 1024})
                    if (
                        unpriv_exposed
                        and effective_port not in unpriv_exposed
                        and not expose_uses_port_env
                        and not runtime_port_env_ref
                    ):
                        warnings.append({
                            "code": "EXPOSE_PORT_MISMATCH",
                            "message": (
                                f"Dockerfile exposes port(s) {unpriv_exposed}, while target HTTP port is {effective_port} "
                                "and $PORT is not referenced in Dockerfile CMD/ENTRYPOINT/ENV."
                            ),
                        })
                        if not explicit_port_configured:
                            recommendations.append(
                                f"Either listen on $PORT (default 8080) or pass http_port={unpriv_exposed[0]} when creating the project."
                            )
                        else:
                            recommendations.append(
                                f"Ensure your server binds 0.0.0.0:{effective_port} (or reads the PORT environment variable)."
                            )

                    if last_user is not None and last_user.lower() in ("root", "0", "0:0", "root:root"):
                        warnings.append({
                            "code": "RUNTIME_USER_ROOT",
                            "message": (
                                f"Final Dockerfile stage sets `USER {last_user}`, but Pangea enforces `runAsUser: 1000` / "
                                "`runAsGroup: 1000` with `readOnlyRootFilesystem: true` inside gVisor."
                            ),
                        })
                        recommendations.append(
                            "Ensure application files are readable by uid 1000:gid 1000 and runtime writes go to `/tmp` (or `/data` when persistent_data is enabled)."
                        )

                    is_nginx_base = "nginx" in final_from and "unprivileged" not in final_from
                    if is_nginx_base and "/tmp" not in df_text:
                        readonly_hits.update({"/var/cache/nginx", "/var/run"})
                    if readonly_hits:
                        paths_str = ", ".join(sorted(readonly_hits))
                        warnings.append({
                            "code": "READ_ONLY_ROOTFS_TRAP",
                            "message": (
                                f"Potential runtime write to read-only root filesystem path(s) ({paths_str}). "
                                "Pangea runs containers with `readOnlyRootFilesystem: true`; only `/tmp` (and `/data` if persistent_data=true) is writable."
                            ),
                        })
                        recommendations.append(
                            "Redirect runtime caches, PID files, and temporary state to `/tmp` (or use `nginxinc/nginx-unprivileged` on port 8080)."
                        )

                    extra_vols = sorted({v for v in volumes if v.rstrip("/") not in ("/tmp", "/data")})
                    if extra_vols:
                        warnings.append({
                            "code": "DOCKERFILE_VOLUME_DECLARATION",
                            "message": (
                                f"Dockerfile declares VOLUME {extra_vols}; Pangea mounts `/tmp` (emptyDir) and optional `/data` (PVC) "
                                "with a read-only rootfs, so undeclared anonymous volumes are not persisted."
                            ),
                        })

                    if _dockerfile_has_embedded_postgres(stages, df_text):
                        warnings.append({
                            "code": "EMBEDDED_POSTGRES_HINT",
                            "message": (
                                "Dockerfile appears to install or run PostgreSQL server inside the application container. "
                                "Discuss database placement options with the user before provisioning: "
                                "(1) SQLite on `/data` (all plans, single replica), "
                                "(2) Pangea self-service Managed PostgreSQL 17 on a stateless rolling project via `pangea postgres enable --apply` / `pangea_enable_postgres` (Mini+ plans; unlocks horizontal autoscaling & workers), or "
                                "(3) external PostgreSQL via `DATABASE_URL` secret (all plans)."
                            ),
                        })
                        recommendations.append(
                            "Run `pangea guide postgres` (or `pangea_guide(topic=\"postgres\")`) to review the 3 database options; keep only PostgreSQL client libraries (e.g. `postgresql-client`/`libpq-dev`/`psycopg`) in the Web Dockerfile when using separated Managed PostgreSQL."
                        )

                    if _dockerfile_has_embedded_redis(stages, df_text):
                        warnings.append({
                            "code": "EMBEDDED_REDIS_HINT",
                            "message": (
                                "Dockerfile appears to install or run a Redis server inside the application container. "
                                "Keep your Web container stateless and use separated Managed Redis (`pangea redis enable --apply` / `pangea_enable_redis`, Mini+ plans) "
                                "or an external `REDIS_URL` secret so Web replicas can autoscale and share queues/caches cleanly."
                            ),
                        })
                        recommendations.append(
                            "Run `pangea guide redis` (or `pangea_guide(topic=\"redis\")`) and keep only Redis client libraries (e.g. `redis`, `ioredis`, `bullmq`) in the Web Dockerfile."
                        )

                    traps = _scan_repo_traps(root)
                    if traps["dotenv_files"]:
                        env_list = ", ".join(traps["dotenv_files"][:5])
                        extra_note = (
                            " Add `.env*` to `.dockerignore` as well so `COPY . .` never bakes secrets into layers."
                            if copy_dot_used and not traps["has_dockerignore_dotenv"]
                            else ""
                        )
                        warnings.append({
                            "code": "DOTENV_FILE_PRESENT",
                            "message": (
                                f"Local dotenv file(s) detected ({env_list}). Pangea source snapshots automatically exclude `.env*` files; "
                                f"configure runtime secrets via `pangea secrets set` or `pangea_set_secrets`.{extra_note}"
                            ),
                        })
                        recommendations.append("Import runtime secrets with `pangea secrets set --env-file .env` (requires chmod 600) or `pangea_set_secrets`.")

                    if traps["sqlite_files"] or traps["prisma_any_sqlite"]:
                        if not persistent_data:
                            warnings.append({
                                "code": "SQLITE_WITHOUT_PERSISTENT_DATA",
                                "message": (
                                    "SQLite database files or Prisma SQLite schema detected while `persistent_data` is false. "
                                    "Rootfs is read-only and `.sqlite`/`.sqlite3` files are excluded from source uploads."
                                ),
                            })
                            recommendations.append(
                                "Enable `persistent_data: true` at project creation and place SQLite database files under `/data` (e.g. `/data/app.db`)."
                            )
                        elif traps["prisma_relative_sqlite"] or traps["sqlite_files"]:
                            warnings.append({
                                "code": "SQLITE_PATH_NOT_UNDER_DATA",
                                "message": (
                                    "SQLite files or relative `file:./...` URL detected in repository. "
                                    "Because the container rootfs is read-only at runtime, initialize and store SQLite files under `/data`."
                                ),
                            })
                            recommendations.append("Point your SQLite path / `DATABASE_URL` to `/data/...` (for example `file:/data/app.db`).")
    else:
        traps = _scan_repo_traps(root)

    archive_bytes: int | None = None
    excluded_files: list[str] = []
    if include_snapshot:
        snap_template = template if template in TEMPLATES else DEFAULT
        snap_dockerfile = chosen_dockerfile if (snap_template == HTTP and dockerfile_relpath_valid) else "Dockerfile"
        try:
            data, skipped = snapshot(root, template=snap_template, dockerfile=snap_dockerfile)
            archive_bytes = len(data)
            excluded_files = skipped
            excluded_sql = [f for f in skipped if f.lower().endswith(".sql")]
            if excluded_sql:
                warnings.append({
                    "code": "SQL_FILE_EXCLUDED",
                    "message": (
                        f"Excluded .sql file(s) from source snapshot ({', '.join(excluded_sql[:5])}): "
                        "dump/backup-named SQL files and .sql files over 2 MiB are excluded automatically."
                    ),
                })
                recommendations.append("Keep database migrations as <=2 MiB .sql files (without dump/backup/export/snapshot in filenames) and never upload database dumps in source.")
        except subprocess.CalledProcessError:
            errors.append({
                "code": "NOT_A_GIT_REPOSITORY",
                "message": "Directory is not a Git repository; Pangea source packaging uses `git ls-files` at the repository root",
            })
            recommendations.append("Run `git init` at the application root directory and ensure `.gitignore` excludes build artifacts.")
        except Fault as exc:
            if not (exc.code == "UNSUPPORTED_APP" and not dockerfile_present_valid):
                errors.append({
                    "code": exc.code,
                    "message": exc.message,
                })
        except ValueError as exc:
            if dockerfile_present_valid or not str(exc).startswith("Dockerfile"):
                errors.append({
                    "code": "SOURCE_SNAPSHOT_INVALID",
                    "message": str(exc),
                })

    return {
        "ok": len(errors) == 0,
        "directory": str(root),
        "errors": errors,
        "warnings": warnings,
        "archive_bytes": archive_bytes,
        "excluded_files": excluded_files,
        "recommendations": recommendations,
    }


class DeployPreflightError(ValueError):
    """Raised when automatic pre-deploy doctor checks find blocking issues."""

    def __init__(self, report: dict):
        self.report = report
        issues = [
            (
                f"[{item['code']}] {item['message']}"
                if item.get("code") and item.get("message")
                else (item.get("message") or item.get("code") or "Preflight error")
            )
            for item in (report.get("errors") or []) + (report.get("warnings") or [])
            if isinstance(item, dict)
        ]
        summary = "; ".join(issues[:3]) if issues else "Offline doctor preflight failed"
        super().__init__(
            f"Deploy blocked by offline pangea doctor preflight: {summary} "
            "(fix the issues above or pass --skip-doctor)"
        )


def preflight_deploy_directory(
    directory: Path,
    *,
    dockerfile: str | None = None,
    skip: bool = False,
    strict: bool = False,
) -> dict | None:
    """Run offline doctor validation before uploading source for HTTP deploys."""
    if skip:
        return None
    report = check_directory(directory, dockerfile=dockerfile, include_snapshot=False)
    if report.get("errors") or (strict and report.get("warnings")):
        raise DeployPreflightError(report)
    return report
