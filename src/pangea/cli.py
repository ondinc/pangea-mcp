"""Agent-friendly JSON CLI. Tokens never appear in argv, URLs or output."""
import argparse
import hashlib
import http.client
from importlib.metadata import version, PackageNotFoundError
import json
import os
import re
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser

import yaml

from .source import snapshot
from .templates import DEFAULT, HTTP, TEMPLATES
from .cli_capability import require_http_capability


_CI_RUNTIME_CHOICES = ("node-22", "node-24", "python-3.12", "python-3.13", "php-8.4", "go-1.24", "rust-1", "jdk-21", "android-sdk", "android-flutter")
_CI_SERVICE_CHOICES = ("postgres-17", "mysql-8", "redis-7", "meilisearch-1")


def read_local_github_token(*, use_gh_auth: bool = False, github_token_file: Path | str | None = None) -> str:
    """Read a temporary GitHub admin token locally without passing secrets in argv or transcripts."""
    if bool(github_token_file) == bool(use_gh_auth):
        raise ValueError("Specify either --github-token-file <path> or --use-gh-auth")
    if use_gh_auth:
        import subprocess
        proc = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            raise RuntimeError("Failed to read token from `gh auth token`; sign in with `gh auth login` or pass --github-token-file")
        token = proc.stdout.strip()
    else:
        path = Path(github_token_file).expanduser()
        if path.is_symlink() or not path.is_file():
            raise ValueError("--github-token-file must be a regular private file")
        st = path.stat()
        if st.st_mode & 0o077:
            raise ValueError("--github-token-file must not grant group/other permissions (chmod 600)")
        if st.st_size > 256:
            raise ValueError("--github-token-file exceeds 256 bytes")
        token = path.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", token):
        raise ValueError("Invalid private GitHub token")
    return token


def _read_private_github_token(args) -> str:
    return read_local_github_token(use_gh_auth=bool(args.use_gh_auth), github_token_file=args.github_token_file)


def _github_api_json(api_path: str, token: str) -> dict:
    req = urllib.request.Request(
        f"https://api.github.com{api_path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "pangea-cli",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _infer_github_repo_from_git(directory: Path | None = None) -> str | None:
    target = Path(".") if directory is None else Path(directory)
    try:
        remote = subprocess.check_output(
            ["git", "-C", str(target), "remote", "get-url", "origin"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"^(?:https?://github\.com/|ssh://git@github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", remote)
    if not m or ".." in m.group(1):
        return None
    return m.group(1)


_PUBLISHED_IMAGE_RE = re.compile(
    r"^[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/pangea/(ws_[0-9a-f]{32})/(prj_[0-9a-f]{32})@(sha256:[0-9a-f]{64})$"
)


def _default_ci_enrollment_name(repo_full_name: str) -> str:
    short = repo_full_name.split("/", 1)[-1].lower()
    slug = re.sub(r"[^a-z0-9-]+", "-", short).strip("-")
    if not slug or not slug[0].isalpha():
        slug = "ci-" + slug if slug else "repo-ci"
    if len(slug) < 2:
        slug = (slug + "-ci")[:31]
    return slug[:31].rstrip("-") or "repo-ci"


def build_ci_register_request(
    *,
    repo: str,
    token: str,
    name: str | None = None,
    branch: str | None = None,
    runtime: str | None = "node-22",
    image: str | None = None,
    services: list[str] | tuple[str, ...] | None = None,
    job_name: str = "test",
    cpu_m: int = 4000,
    memory_mib: int = 4096,
    scratch_mib: int = 8192,
    timeout_seconds: int = 1800,
    workflows: str = "same-repo",
) -> dict:
    repo_arg = (repo or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}", repo_arg) or ".." in repo_arg:
        raise ValueError("--repo must be canonical <owner>/<repository>")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", job_name or ""):
        raise ValueError("Invalid --job-name")
    if bool(runtime) == bool(image):
        raise ValueError("Specify either runtime preset or explicit image")
    user = _github_api_json("/user", token)
    gh_repo = _github_api_json(f"/repos/{repo_arg}", token)
    login = user.get("login")
    repo_id = gh_repo.get("id")
    if not isinstance(login, str) or not login or type(repo_id) is not int or repo_id <= 0:
        raise RuntimeError("Could not resolve authenticated GitHub user and numeric repository ID")
    full_name = gh_repo.get("full_name") if isinstance(gh_repo.get("full_name"), str) else repo_arg
    resolved_name = name or _default_ci_enrollment_name(full_name)
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", resolved_name):
        raise ValueError("--name must match ^[a-z][a-z0-9-]{1,30}$")
    resolved_branch = branch or (gh_repo.get("default_branch") if isinstance(gh_repo.get("default_branch"), str) else "main")
    job: dict = {
        "default_container": "app",
        "resources": {
            "cpu_m": cpu_m,
            "memory_mib": memory_mib,
            "scratch_mib": scratch_mib,
        },
        "timeout_seconds": timeout_seconds,
    }
    if runtime:
        job["runtime"] = runtime
    else:
        job["image"] = image
    if services:
        job["services"] = list(dict.fromkeys(services))
    return {
        "name": resolved_name,
        "repository": full_name,
        "repository_id": repo_id,
        "branch": resolved_branch,
        "actors": [login],
        "workflows": workflows,
        "jobs": {job_name: job},
    }


def _build_ci_register_request(args, token: str) -> dict:
    return build_ci_register_request(
        repo=args.repo,
        token=token,
        name=args.name,
        branch=args.branch,
        runtime=args.runtime,
        services=args.services,
        job_name=args.job_name,
        cpu_m=args.cpu_m,
        memory_mib=args.memory_mib,
        scratch_mib=args.scratch_mib,
        timeout_seconds=args.timeout_seconds,
        workflows=args.workflows,
    )


def http_config(value):
    from .generic_http import validate_config
    from .store import Fault
    if not isinstance(value, dict):
        raise ValueError('Dockerfile HTTP projects require explicit HTTP configuration')
    try:
        return dict(validate_config(value))
    except Fault:
        raise ValueError('Invalid HTTP runtime configuration') from None


MUTABLE_HTTP_KEYS = frozenset({"resources", "scratch_mib", "runtime_class", "autoscaling", "processes", "postgres"})


def _immutable_http_config(raw):
    return {k: v for k, v in http_config(raw).items() if k not in MUTABLE_HTTP_KEYS}


def http_matches_request(actual_raw, requested_http):
    """Compare server http config with the client request, allowing server-applied shared resource defaults."""
    actual = http_config(actual_raw)
    if actual == requested_http:
        return True
    if "resources" not in requested_http and "resources" in actual:
        return actual == {**requested_http, "resources": actual["resources"]}
    return False


def profile_path(name=None):
    chosen = name if name is not None else os.environ.get("PANGEA_PROFILE")
    raw_cfg = os.environ.get("PANGEA_CLIENT_CONFIG", "~/.config/pangea/client.json")
    expanded = Path(os.path.expandvars(raw_cfg)).expanduser()
    if chosen:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", chosen):
            raise ValueError("Profile name must be 1–40 letters, digits, underscores or hyphens")
        return expanded.parent / "profiles" / (chosen + ".json")
    return expanded


def _load_client_profile(path: Path) -> "Client":
    try:
        st = path.stat()
    except FileNotFoundError:
        raise ValueError(
            f"Client credentials not found at {path}. "
            "Connect at https://pangea.host/console/connect or run `pangea guide` for offline documentation."
        ) from None
    if st.st_mode & 0o077:
        raise ValueError("Client credentials must be chmod 600")
    return Client(json.loads(path.read_text()))


def _write_private_profile(path: Path, profile: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(profile))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _pending_login_path(name=None):
    p = profile_path(name)
    chosen = name if name is not None else os.environ.get("PANGEA_PROFILE")
    return p.parent / (f"pending-login-{p.stem}.json" if chosen else "pending-login.json")


def _device_login(
    raw_ep: str,
    *,
    label: str | None = None,
    read_only: bool = False,
    no_browser: bool = False,
    profile_name: str | None = None,
    mode: str = "interactive",
    wait_seconds: float | None = None,
    force: bool = False,
) -> dict:
    if mode not in ("interactive", "start", "finish"):
        raise ValueError("Invalid login mode")
    ep = endpoint(raw_ep)
    p = urllib.parse.urlsplit(ep)
    origin = f"{p.scheme}://{p.netloc}"
    ca = os.environ.get("PANGEA_CA_FILE", "").strip()
    handlers = [NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca))] if ca else [NoRedirect]
    opener = urllib.request.build_opener(*handlers)

    def post(target_origin: str, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(f"{target_origin}{path}", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST")
        try:
            with opener.open(req, timeout=20) as r:
                d = json.loads(r.read(262144).decode("utf-8", errors="replace"))
                return r.status, d if isinstance(d, dict) else {}
        except urllib.error.HTTPError as exc:
            try:
                d = json.loads(exc.read(65536).decode("utf-8", errors="replace") if exc.fp else "{}")
            except ValueError:
                d = {}
            return exc.code, d if isinstance(d, dict) else {}

    pend_path = _pending_login_path(profile_name)
    prof_path = profile_path(profile_name)

    if mode == "finish":
        if pend_path.is_symlink() or not pend_path.is_file():
            raise ValueError("No pending CLI login found; run `pangea login --start` first")
        st_info = pend_path.stat()
        if st_info.st_mode & 0o077 or st_info.st_size > 4096:
            raise ValueError("Pending CLI login file must be chmod 600")
        pending = json.loads(pend_path.read_text(encoding="utf-8"))
        if not isinstance(pending, dict) or not all(isinstance(pending.get(k), str) and pending.get(k) for k in ("device_code", "origin", "endpoint", "verification_url", "user_code")):
            pend_path.unlink(missing_ok=True)
            raise ValueError("Invalid pending CLI login state; run `pangea login --start` again")
        ep = endpoint(pending["endpoint"])
        ep_parts = urllib.parse.urlsplit(ep)
        origin = f"{ep_parts.scheme}://{ep_parts.netloc}"
        if float(pending.get("expires_at") or 0) <= time.time():
            pend_path.unlink(missing_ok=True)
            raise ValueError("Pending CLI login expired; run `pangea login --start` again")
        device_code = pending["device_code"]
        url = pending["verification_url"]
        user_code = pending["user_code"]
        iv = max(0.05, min(10.0, float(pending.get("interval") or 3)))
        wait_limit = max(0.0, min(600.0, 15.0 if wait_seconds is None else float(wait_seconds)))
    else:
        if mode == "start" and not force and prof_path.is_file() and not prof_path.is_symlink() and not (prof_path.stat().st_mode & 0o077):
            try:
                existing = json.loads(prof_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("token"):
                    me = Client({"endpoint": endpoint(str(existing.get("endpoint") or ep)), "token": str(existing["token"])}).call("/v1/me")
                    out = {"status": "already_signed_in", "me": me}
                    print(json.dumps(out))
                    return out
            except Exception:
                pass
        dev_label = re.sub(r"[\r\n\t\0]+", " ", label or f"{socket.gethostname() or 'CLI'} CLI").strip()[:80] or "Pangea CLI"
        code, s = post(origin, "/api/cli/device/start", {"label": dev_label, "read_only": bool(read_only)})
        if code != 200 or not s.get("device_code") or not s.get("user_code"):
            raise ValueError(f"Unable to start browser CLI login (HTTP {code})")
        device_code = str(s["device_code"])
        user_code = str(s["user_code"])
        url = str(s.get("verification_url_complete") or s["verification_url"])
        iv = max(0.05, min(10.0, float(s.get("interval") or 3)))
        exp_in = int(max(1.0, min(900.0, float(s.get("expires_in") or 600))))
        if mode == "start":
            _write_private_profile(pend_path, {"origin": origin, "endpoint": ep, "device_code": device_code, "user_code": user_code, "verification_url": url, "expires_at": int(time.time()) + exp_in, "interval": iv})
            res = {"status": "pending_approval", "approval_url": url, "user_code": user_code, "expires_in": exp_in, "next_command": "pangea login --finish"}
            print(json.dumps(res))
            print(f"Approve CLI access in your browser: {url} (code: {user_code})\nThen run: pangea login --finish", file=sys.stderr)
            return res
        print(f"Open this URL in your browser to approve CLI access:\n  {url}\nConfirmation code: {user_code}", file=sys.stderr)
        headless = sys.platform.startswith("linux") and (os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY")) and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        if not no_browser and not headless:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        wait_limit = float(exp_in)

    end = time.monotonic() + wait_limit
    while True:
        st, b = post(origin, "/api/cli/device/poll", {"device_code": device_code})
        v = b.get("status")
        if st == 200 and v == "approved":
            tok = str(b.get("token") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,512}", tok):
                raise ValueError("Invalid CLI token")
            prof = {"endpoint": endpoint(str(b.get("endpoint") or ep)), "token": tok}
            me = Client(prof).call("/v1/me")
            _write_private_profile(prof_path, prof)
            if mode == "finish":
                pend_path.unlink(missing_ok=True)
            print(json.dumps(me))
            return me
        if st == 403 or v == "access_denied":
            if mode == "finish":
                pend_path.unlink(missing_ok=True)
            raise ValueError("CLI login was denied in the browser")
        if st == 410 or v == "expired":
            if mode == "finish":
                pend_path.unlink(missing_ok=True)
            raise ValueError("CLI login expired before approval; run `pangea login` again")
        if st not in (200, 429, 502, 503, 504):
            raise ValueError(f"Unexpected login status (HTTP {st})")
        rem = end - time.monotonic()
        if rem < iv:
            break
        time.sleep(iv)
    if mode == "finish":
        raise ValueError(f"Waiting for browser approval. Open {url} (code {user_code}), click Approve, then run `pangea login --finish` again.")
    raise ValueError("CLI login timed out; run `pangea login` again")


def endpoint(value):
    parsed = urllib.parse.urlsplit(value)
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/", "/api/agent", "/api/agent/")):
        raise ValueError("Endpoint must be an origin or its /api/agent bridge, without credentials or query")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("HTTPS is required except for a loopback development endpoint")
    return value.rstrip("/")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("API redirect refused; never forward a management token to another host")


_OIDC_EXCHANGE_CACHE: dict[tuple[str, str, str, str], str] = {}


def _parse_oidc_bool(raw: str) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned or cleaned in ("0", "false", "no", "off"):
        return False
    if cleaned in ("1", "true", "yes", "on"):
        return True
    raise ValueError("Invalid PANGEA_OIDC value; expected 1/true/yes or 0/false/no")


def _oidc_audience_for_endpoint(base_endpoint: str) -> str:
    explicit = os.environ.get("PANGEA_OIDC_AUDIENCE", "").strip()
    if explicit:
        return explicit
    parsed = urllib.parse.urlsplit(base_endpoint)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Invalid PANGEA_ENDPOINT for OIDC audience")
    return f"{parsed.scheme}://{parsed.netloc}"


def _oidc_timeout_seconds() -> float:
    raw = os.environ.get("PANGEA_OIDC_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return 15.0
    try:
        value = float(raw)
    except ValueError:
        raise ValueError("Invalid PANGEA_OIDC_TIMEOUT_SECONDS") from None
    if not (1.0 <= value <= 60.0):
        raise ValueError("PANGEA_OIDC_TIMEOUT_SECONDS must be between 1 and 60")
    return value


def _validate_oidc_request_url(raw_url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(raw_url)
    host = (parsed.hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not parsed.netloc or (parsed.scheme != "https" and not (parsed.scheme == "http" and is_loopback)):
        raise ValueError("ACTIONS_ID_TOKEN_REQUEST_URL must be an https:// URL")
    return parsed


def _oidc_http_json(
    req: urllib.request.Request,
    *,
    timeout: float,
    context_label: str,
) -> dict:
    opener = urllib.request.build_opener(NoRedirect)
    attempts = 3
    for attempt in range(attempts):
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(262144).decode("utf-8", errors="replace")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise RuntimeError(f"{context_label} returned non-object JSON")
            return data
        except urllib.error.HTTPError as exc:
            body_text = exc.read(16384).decode("utf-8", errors="replace") if exc.fp else ""
            if exc.code in (429, 502, 503, 504) and attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
                continue
            detail = f"HTTP {exc.code}"
            try:
                err_json = json.loads(body_text)
                err_obj = err_json.get("error") if isinstance(err_json, dict) else None
                if isinstance(err_obj, dict) and err_obj.get("code") and err_obj.get("message"):
                    detail = f"HTTP {exc.code} {err_obj['code']}: {err_obj['message']}"
                elif isinstance(err_json, dict) and err_json.get("message"):
                    detail = f"HTTP {exc.code}: {err_json['message']}"
            except ValueError:
                pass
            raise RuntimeError(f"{context_label} failed ({detail})") from None
        except urllib.error.URLError as exc:
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise RuntimeError(f"{context_label} connection failed: {exc.reason}") from None
    raise RuntimeError(f"{context_label} failed")


def exchange_github_oidc_token(api_endpoint: str) -> str:
    base_ep = endpoint(api_endpoint)
    req_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "").strip()
    req_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "").strip()
    if not req_url or not req_token:
        raise RuntimeError(
            "PANGEA_OIDC is enabled, but ACTIONS_ID_TOKEN_REQUEST_URL and ACTIONS_ID_TOKEN_REQUEST_TOKEN are not set "
            "(ensure GitHub Actions job sets `permissions: { id-token: write }`)"
        )
    parsed_req = _validate_oidc_request_url(req_url)
    audience = _oidc_audience_for_endpoint(base_ep)
    parsed_ep = urllib.parse.urlsplit(base_ep)
    if parsed_ep.path in ("", "/"):
        exchange_url = f"{parsed_ep.scheme}://{parsed_ep.netloc}/api/agent/ci/oidc/exchange"
    else:
        exchange_url = f"{base_ep}/ci/oidc/exchange"
    req_token_digest = hashlib.sha256(req_token.encode("utf-8")).hexdigest()
    cache_key = (exchange_url, audience, req_url, req_token_digest)
    cached = _OIDC_EXCHANGE_CACHE.get(cache_key)
    if cached:
        return cached

    timeout = _oidc_timeout_seconds()
    query_items = [
        (k, v)
        for (k, v) in urllib.parse.parse_qsl(parsed_req.query, keep_blank_values=True)
        if k != "audience"
    ]
    query_items.append(("audience", audience))
    token_req_url = urllib.parse.urlunsplit((
        parsed_req.scheme,
        parsed_req.netloc,
        parsed_req.path,
        urllib.parse.urlencode(query_items),
        "",
    ))
    gh_req = urllib.request.Request(
        token_req_url,
        headers={"Authorization": f"Bearer {req_token}", "Accept": "application/json"},
        method="GET",
    )
    gh_resp = _oidc_http_json(gh_req, timeout=timeout, context_label="GitHub Actions OIDC token request")
    oidc_jwt = str(gh_resp.get("value") or "").strip()
    if not oidc_jwt:
        raise RuntimeError("GitHub Actions OIDC response did not contain a token value")

    ex_req = urllib.request.Request(
        exchange_url,
        data=json.dumps({"oidc_token": oidc_jwt}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    ex_resp = _oidc_http_json(ex_req, timeout=timeout, context_label="Pangea CI OIDC exchange")
    ci_tok = str(ex_resp.get("token") or "").strip()
    if not re.fullmatch(r"pga_ci_[A-Za-z0-9_-]{32,512}", ci_tok):
        raise RuntimeError("Pangea CI OIDC exchange returned an invalid token")
    _OIDC_EXCHANGE_CACHE[cache_key] = ci_tok
    return ci_tok


class Client:
    def __init__(self, profile):
        self.endpoint = endpoint(profile["endpoint"])
        self.token = profile["token"]
        self.opener = urllib.request.build_opener(NoRedirect)

    def call(self, path, method="GET", body=None, key=None):
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            else:
                headers["Content-Type"] = "application/gzip"
        if key:
            headers["Idempotency-Key"] = key
        clean_path = path.split("?", 1)[0]
        is_project_rename = method == "PATCH" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}", clean_path))
        is_autoscaling_put = method == "PUT" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/autoscaling", clean_path))
        is_autoscaling_delete = method == "DELETE" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/autoscaling", clean_path))
        is_processes_put = method == "PUT" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/processes", clean_path))
        is_processes_delete = method == "DELETE" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/processes", clean_path))
        is_postgres_put = method == "PUT" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/postgres", clean_path))
        is_postgres_delete = method == "DELETE" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/postgres", clean_path))
        is_redis_put = method == "PUT" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/redis", clean_path))
        is_redis_delete = method == "DELETE" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/redis", clean_path))
        is_idle_sleep_put = method == "PUT" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/idle-sleep", clean_path))
        can_retry_busy = (
            method == "GET"
            or is_project_rename
            or is_autoscaling_put
            or is_autoscaling_delete
            or is_processes_put
            or is_processes_delete
            or is_postgres_put
            or is_postgres_delete
            or is_redis_put
            or is_redis_delete
            or is_idle_sleep_put
            or bool(key)
        )
        is_source_upload = method == "PUT" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}/sources", clean_path))
        is_idempotent_put = method == "PUT" and bool(
            re.fullmatch(
                r"(?:/v1/projects/prj_[0-9a-f]{32}/(?:sources|secrets|secret-sets)|/v1/secret-sets/[a-z][a-z0-9-]{1,62})",
                clean_path,
            )
        )
        is_project_delete = method == "DELETE" and bool(re.fullmatch(r"/v1/projects/prj_[0-9a-f]{32}", clean_path))
        can_retry_gateway = (
            method == "GET"
            or is_idempotent_put
            or is_project_delete
            or is_project_rename
            or is_autoscaling_put
            or is_autoscaling_delete
            or is_processes_put
            or is_processes_delete
            or is_postgres_put
            or is_postgres_delete
        )
        can_retry_readiness = can_retry_busy or is_idempotent_put or is_project_delete
        req_timeout = 180 if is_source_upload else 60
        delays = (0.5, 1.0, 2.0, 3.0)
        readiness_delays = (1.0, 2.0, 4.0, 6.0, 8.0, 10.0, 10.0)
        for attempt in range(max(len(delays), len(readiness_delays)) + 1):
            request = urllib.request.Request(self.endpoint + path, data=body, headers=headers, method=method)
            try:
                with self.opener.open(request, timeout=req_timeout) as response:
                    data = response.read(1024 * 1024 + 1)
                    if len(data) > 1024 * 1024:
                        raise ValueError("API response exceeds client bound")
                    return json.loads(data)
            except urllib.error.HTTPError as exc:
                raw = exc.read(8192)
                if exc.code == 429 and can_retry_busy and attempt < len(delays):
                    retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                    wait_s = min(5.0, float(retry_after)) if retry_after.isdigit() else delays[attempt]
                    time.sleep(max(0.1, wait_s))
                    continue
                try:
                    detail = json.loads(raw)
                except ValueError:
                    detail = {"error": {"code": "HTTP_ERROR", "message": str(exc.code)}}
                err_code = (
                    detail.get("error", {}).get("code")
                    if isinstance(detail, dict) and isinstance(detail.get("error"), dict)
                    else None
                )
                if (
                    exc.code in (403, 503)
                    and err_code in ("RUNTIME_NOT_READY", "HOSTING_NOT_READY")
                    and can_retry_readiness
                    and attempt < len(readiness_delays)
                ):
                    time.sleep(readiness_delays[attempt])
                    continue
                if (
                    exc.code in (502, 503, 504)
                    and (
                        (can_retry_gateway and err_code in ("HTTP_ERROR", "UPSTREAM_UNAVAILABLE", "CONNECTION_INTERRUPTED", None))
                        or (bool(key) and err_code in ("HTTP_ERROR", "UPSTREAM_UNAVAILABLE", None))
                    )
                    and attempt < len(readiness_delays)
                ):
                    time.sleep(readiness_delays[attempt])
                    continue
                raise ValueError(json.dumps(detail)) from None
            except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionResetError):
                if can_retry_gateway and attempt < len(readiness_delays):
                    time.sleep(readiness_delays[attempt])
                    continue
                raise

    def download(self, path, dest_path: Path, *, max_bytes=513 * 1024 * 1024, expected_sha256=None, expected_bytes=None):
        dest = validate_local_output_path(dest_path)
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/gzip, application/json"}
        delays = (0.5, 1.0, 2.0, 3.0)
        for attempt in range(len(delays) + 1):
            request = urllib.request.Request(self.endpoint + path, headers=headers, method="GET")
            try:
                with self.opener.open(request, timeout=180) as response:
                    hdr_sha = (response.headers.get("X-Content-SHA256") or "").strip().lower() if response.headers else ""
                    if expected_sha256 and hdr_sha and hdr_sha != expected_sha256.lower():
                        raise ValueError("Download X-Content-SHA256 header does not match operation result")
                    target_sha = (expected_sha256 or hdr_sha).lower()
                    if target_sha and not re.fullmatch(r"[0-9a-f]{64}", target_sha):
                        raise ValueError("Invalid SHA-256 digest metadata on export response")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if dest.parent.is_symlink() or dest.is_symlink():
                        raise ValueError("Refusing to write export through a symlink")
                    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(tmp, flags, 0o600)
                    digest = hashlib.sha256()
                    total = 0
                    try:
                        with os.fdopen(fd, "wb") as out:
                            while True:
                                chunk = response.read(65536)
                                if not chunk:
                                    break
                                total += len(chunk)
                                if total > max_bytes:
                                    raise ValueError("Downloaded export exceeds maximum allowed size")
                                digest.update(chunk)
                                out.write(chunk)
                            out.flush()
                            os.fsync(out.fileno())
                        actual_sha = digest.hexdigest()
                        if expected_bytes is not None and total != expected_bytes:
                            raise ValueError(f"Downloaded byte count ({total}) does not match expected ({expected_bytes})")
                        if target_sha and actual_sha != target_sha:
                            raise ValueError("Downloaded export SHA-256 verification failed")
                        if dest.is_symlink() or (dest.exists() and dest.is_dir()):
                            raise ValueError("Refusing to overwrite symlink or directory")
                        os.replace(tmp, dest)
                        os.chmod(dest, 0o600)
                    finally:
                        tmp.unlink(missing_ok=True)
                    return {"bytes": total, "sha256": actual_sha, "output_path": str(dest.resolve())}
            except urllib.error.HTTPError as exc:
                raw = exc.read(8192)
                if exc.code == 429 and attempt < len(delays):
                    retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
                    wait_s = min(5.0, float(retry_after)) if retry_after.isdigit() else delays[attempt]
                    time.sleep(max(0.1, wait_s))
                    continue
                try:
                    detail = json.loads(raw)
                except ValueError:
                    detail = {"error": {"code": "HTTP_ERROR", "message": str(exc.code)}}
                raise ValueError(json.dumps(detail)) from None

    def publish_image(
        self,
        project_id: str,
        archive_path: Path | None = None,
        *,
        request_key: str | None = None,
        resume: bool = False,
        poll_timeout: int = 300,
        from_docker: str | None = None,
        platform: str = "linux/amd64",
    ) -> dict:
        if not re.fullmatch(r"prj_[0-9a-f]{32}", project_id):
            raise ValueError("Invalid project ID")
        if (archive_path is None) == (from_docker is None):
            raise ValueError("Specify either archive_path or from_docker (not both, not neither)")
        raw_archive: Path | None = None
        if archive_path is not None:
            raw_archive = Path(archive_path).expanduser()
            if raw_archive.is_symlink() or not raw_archive.is_file():
                raise ValueError(f"OCI image archive must be a regular non-symlink file: {raw_archive}")

        from .oci import validate as validate_oci
        from .oci_pack import export_docker_image, normalize_oci_archive

        with tempfile.TemporaryDirectory(prefix="pangea-oci-") as tmp_dir:
            normalized_dst = Path(tmp_dir) / "normalized.tar"
            if from_docker is not None:
                archive, _ = export_docker_image(from_docker, normalized_dst, platform=platform)
            else:
                assert raw_archive is not None
                archive, _ = normalize_oci_archive(raw_archive, normalized_dst, platform=platform)

            image_digest = validate_oci(archive)
            size = archive.stat().st_size
            hasher = hashlib.sha256()
            with archive.open("rb") as f:
                while chunk := f.read(1024 * 1024):
                    hasher.update(chunk)
            archive_sha256 = hasher.hexdigest()

            if request_key is not None:
                key = request_key
            elif resume:
                key = "image_" + hashlib.sha256(
                    json.dumps([self.endpoint, project_id, image_digest, archive_sha256], separators=(",", ":")).encode()
                ).hexdigest()[:48]
            else:
                key = uuid.uuid4().hex
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", key):
                raise ValueError("Request key must contain 16–100 letters, digits, underscores or hyphens")

            headers = {
                "Authorization": "Bearer " + self.token,
                "Accept": "application/json",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(size),
                "Idempotency-Key": key,
                "X-Pangea-Image-Digest": image_digest,
                "X-Pangea-Archive-SHA256": archive_sha256,
            }
            url = f"{self.endpoint}/v1/projects/{project_id}/images"
            delays = (0.5, 1.0, 2.0, 4.0)
            result = None
            for attempt in range(len(delays) + 1):
                with archive.open("rb") as stream:
                    req = urllib.request.Request(url, data=stream, headers=headers, method="POST")
                    try:
                        with self.opener.open(req, timeout=600) as response:
                            raw = response.read(1024 * 1024 + 1)
                            if len(raw) > 1024 * 1024:
                                raise ValueError("API response exceeds client bound")
                            result = json.loads(raw)
                            break
                    except urllib.error.HTTPError as exc:
                        raw = exc.read(16384)
                        try:
                            detail = json.loads(raw)
                        except ValueError:
                            detail = {"error": {"code": "HTTP_ERROR", "message": str(exc.code)}}
                        if exc.code == 409 and isinstance(detail, dict) and detail.get("request") == key:
                            result = detail
                            break
                        if exc.code in (429, 502, 503, 504) and attempt < len(delays):
                            time.sleep(delays[attempt])
                            continue
                        raise ValueError(json.dumps(detail)) from None
                    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, ConnectionResetError):
                        if attempt < len(delays):
                            time.sleep(delays[attempt])
                            continue
                        raise

        if not isinstance(result, dict):
            raise ValueError("Unexpected response from image publish endpoint")
        deadline = time.monotonic() + max(1, poll_timeout)
        polls = 0
        while result.get("state") not in ("published", "failed"):
            if time.monotonic() >= deadline:
                raise ValueError(f"Timed out waiting for image publication receipt {key}")
            time.sleep(0.5 if polls < 4 else 1.5)
            polls += 1
            result = self.call(f"/v1/projects/{project_id}/images/requests/{key}")
        if result.get("state") == "failed":
            raise ValueError(json.dumps({"error": {"code": result.get("error_code") or "IMAGE_PUBLISH_FAILED", "message": "Image publication failed"}}))
        return result


ALIAS_SLUG_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")


def validate_alias_slug(slug: str) -> str:
    if isinstance(slug, str) and slug.endswith(".pangea.host"):
        slug = slug[: -len(".pangea.host")]
    if (not isinstance(slug, str) or not (3 <= len(slug) <= 40)
            or not ALIAS_SLUG_RE.fullmatch(slug) or slug.startswith("p-")):
        raise ValueError("Alias slug must be 3–40 lowercase letters, digits, or single hyphens and must not start with 'p-'")
    return slug


CUSTOM_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
RESERVED_DOMAIN_TLDS = frozenset({"localhost", "local", "internal", "test", "invalid", "example", "onion", "arpa"})


def validate_custom_domain(hostname: str) -> str:
    if not isinstance(hostname, str):
        raise ValueError("Custom domain must be a valid external hostname")
    host = hostname.strip().lower()
    if (not (4 <= len(host) <= 240)
            or not CUSTOM_DOMAIN_RE.fullmatch(host)
            or host == "pangea.host" or host.endswith(".pangea.host")
            or host.rsplit(".", 1)[-1] in RESERVED_DOMAIN_TLDS):
        raise ValueError("Custom domain must be a valid lowercase hostname (e.g. app.yourdomain.com, not *.pangea.host)")
    return host


def validate_local_output_path(raw_path: Path | str) -> Path:
    text = str(raw_path)
    if not text.strip() or "\x00" in text:
        raise ValueError("Invalid output path")
    candidate = Path(text).expanduser()
    raw_abs = candidate if candidate.is_absolute() else (Path.cwd() / candidate)
    if raw_abs.is_symlink():
        raise ValueError("Output path must not be a symlink")
    parent_real = raw_abs.parent.resolve()
    cur = parent_real / raw_abs.name
    if cur.is_symlink():
        raise ValueError("Output path must not be a symlink")
    if cur.exists() and cur.is_dir():
        raise ValueError("Output path points to an existing directory")
    return cur


def _validate_linked_yaml(config):
    required = {"version", "endpoint", "workspace", "project", "template", "profile"}
    optional = set()
    if isinstance(config, dict) and config.get("template") == HTTP:
        required.add("http")
        optional.update({"dockerfile", "secret_sets", "preview", "waf"})
        http_config(config.get("http"))
    if (
        not isinstance(config, dict)
        or not (required <= set(config) <= (required | optional))
        or config.get("version") != 1
        or config.get("template") not in TEMPLATES
        or config.get("profile") != "internal-small"
    ):
        raise ValueError("Unsupported pangea.yaml configuration; unknown fields are not silently ignored")
    if "dockerfile" in config and (not isinstance(config["dockerfile"], str) or not config["dockerfile"].strip()):
        raise ValueError("pangea.yaml dockerfile must be a non-empty string")
    if "secret_sets" in config and config["secret_sets"] is not None:
        from .previews import _validate_yaml_secret_sets
        _validate_yaml_secret_sets(config["secret_sets"], "pangea.yaml secret_sets")
    if "preview" in config and not isinstance(config["preview"], dict):
        raise ValueError("pangea.yaml preview section must be a mapping")
    if "waf" in config and config["waf"] is not None:
        from .waf_protection import validate_waf_config
        validate_waf_config(config["waf"])
    return config


def build_logs_query(
    *,
    component: str = "web",
    tail: int | None = None,
    since: str | None = None,
    previous: bool = False,
) -> str:
    params: dict[str, str] = {"component": component}
    if tail is not None:
        if tail < 1 or tail > 500:
            raise ValueError("--tail must be between 1 and 500")
        params["tail"] = str(tail)
    if since is not None:
        from .log_demand import parse_since
        parse_since(since)
        params["since"] = since
    if previous:
        params["previous"] = "true"
    return "?" + urllib.parse.urlencode(params)


def fetch_logs_with_retry(
    client,
    path: str,
    *,
    retries: int = 2,
    delay: float = 2.5,
    sleep_fn=time.sleep,
) -> dict:
    for attempt in range(retries + 1):
        try:
            return client.call(path)
        except RuntimeError as exc:
            if "OBSERVATION_UNAVAILABLE" in str(exc) and attempt < retries:
                sleep_fn(delay)
                continue
            raise
    raise RuntimeError("OBSERVATION_UNAVAILABLE")


def follow_logs(
    client,
    base: str,
    *,
    component: str = "web",
    tail: int | None = None,
    since: str | None = None,
    previous: bool = False,
    interval: float = 2.0,
    sleep_fn=time.sleep,
    out=None,
    max_polls: int | None = None,
) -> None:
    if previous:
        raise ValueError("Cannot combine --follow with --previous")
    from .log_demand import diff_follow_lines

    stream = sys.stdout if out is None else out
    seen_lines: list[str] = []
    polls = 0
    while True:
        query = build_logs_query(
            component=component,
            tail=tail if polls == 0 else None,
            since=since,
            previous=False,
        )
        try:
            res = client.call(base + "/logs" + query)
        except RuntimeError as exc:
            if "OBSERVATION_UNAVAILABLE" in str(exc):
                polls += 1
                if max_polls is not None and polls >= max_polls:
                    break
                sleep_fn(interval)
                continue
            raise
        text = res.get("text") if isinstance(res, dict) else None
        if isinstance(text, str) and text:
            cur_lines = text.splitlines()
            new_lines = diff_follow_lines(seen_lines, cur_lines)
            if new_lines:
                stream.write("\n".join(new_lines) + "\n")
                stream.flush()
            seen_lines = cur_lines
        polls += 1
        if max_polls is not None and polls >= max_polls:
            break
        sleep_fn(interval)


def resolve_target_project(client, project_arg: str | None = None, directory: Path | None = None) -> tuple[str, dict]:
    if project_arg is not None:
        if not isinstance(project_arg, str) or not project_arg.strip():
            raise ValueError("Project argument must be a non-empty project ID or name")
        target = project_arg.strip()
        if re.fullmatch(r"prj_[0-9a-f]{32}", target):
            proj = client.call("/v1/projects/" + target)
            return target, proj
        if re.fullmatch(r"[a-z][a-z0-9-]{1,39}", target):
            listing = client.call("/v1/projects").get("projects")
            if not isinstance(listing, list):
                raise ValueError("Project listing is unavailable")
            matches = [p for p in listing if isinstance(p, dict) and p.get("name") == target]
            if not matches:
                raise ValueError(f"Project not found: {target}")
            if len(matches) > 1:
                raise ValueError(f"Multiple accessible projects named '{target}'; specify project ID (prj_...)")
            pid = matches[0]["id"]
            return pid, client.call("/v1/projects/" + pid)
        raise ValueError("Invalid project identifier; expected prj_<32hex> or project name")
    dir_path = Path(".") if directory is None else Path(directory).expanduser()
    cfg_file = dir_path / "pangea.yaml"
    if not cfg_file.is_file() or cfg_file.is_symlink():
        raise ValueError("Specify a project ID/name or run inside a directory containing pangea.yaml")
    config = _validate_linked_yaml(yaml.safe_load(cfg_file.read_text(encoding="utf-8")))
    me = client.call("/v1/me")
    accessible = me.get("accessible_workspaces") if isinstance(me.get("accessible_workspaces"), list) else [me.get("workspace")]
    if config["endpoint"] != client.endpoint or config["workspace"] not in accessible:
        raise ValueError("Project target differs from authenticated profile")
    pid = config["project"]
    if not isinstance(pid, str) or not re.fullmatch(r"prj_[0-9a-f]{32}", pid):
        raise ValueError("Invalid project ID in pangea.yaml")
    return pid, client.call("/v1/projects/" + pid)


def run_export_download(
    client,
    *,
    project_arg: str | None = None,
    directory: Path | None = None,
    output_path: Path | str | None = None,
    request_key: str | None = None,
    wait_seconds: int = 300,
    sleep_fn=time.sleep,
) -> dict:
    pid, proj = resolve_target_project(client, project_arg, directory)
    key = request_key or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", key):
        raise ValueError("Request key must contain 16–100 letters, digits, underscores or hyphens")
    op = client.call(f"/v1/projects/{pid}/export", "POST", None, key)
    deadline = time.monotonic() + max(1, wait_seconds)
    polls = 0
    while op.get("status") in ("queued", "running"):
        if time.monotonic() >= deadline:
            raise ValueError(f"Timed out waiting for export operation {op.get('id')} (status={op.get('status')})")
        sleep_fn(0.25 if polls < 4 else 1.0)
        polls += 1
        op = client.call("/v1/operations/" + op["id"])
    if op.get("status") != "succeeded" or not isinstance(op.get("result"), dict):
        err = op.get("error") or op.get("status") or "EXPORT_FAILED"
        raise ValueError(f"Data export failed: {err}")
    res = op["result"]
    export_id = res.get("export_id")
    expected_sha = res.get("sha256")
    expected_bytes = res.get("bytes")
    if not isinstance(export_id, str) or not re.fullmatch(r"exp_[0-9a-f]{32}", export_id):
        raise ValueError("Export operation returned an invalid export_id")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(res.get("created_at") or time.time()))
    proj_name = proj.get("name") or pid
    if output_path is not None:
        dest = validate_local_output_path(output_path)
    else:
        base_dir = Path(directory).expanduser().resolve() if directory is not None else Path.cwd()
        dest = validate_local_output_path(base_dir / f"{proj_name}-data-{stamp}.tar.gz")
    dl = client.download(
        f"/v1/projects/{pid}/exports/{export_id}/download",
        dest,
        expected_sha256=expected_sha,
        expected_bytes=expected_bytes if type(expected_bytes) is int else None,
    )
    return {
        "project": pid,
        "name": proj_name,
        "operation_id": op["id"],
        "export_id": export_id,
        "output_path": dl["output_path"],
        "bytes": dl["bytes"],
        "sha256": dl["sha256"],
        "application_resumed": res.get("application_resumed"),
    }


def link_project(client, project_id, directory):
    """Authenticate and link an existing owned project; never create or retarget it."""
    if not re.fullmatch(r"prj_[0-9a-f]{32}", project_id):
        raise ValueError("Invalid project ID")
    target = directory / "pangea.yaml"
    if target.is_symlink():
        raise ValueError("pangea.yaml must not be a symlink")
    me = client.call("/v1/me")
    project = client.call("/v1/projects/" + project_id)
    accessible = me.get("accessible_workspaces") if isinstance(me.get("accessible_workspaces"), list) else [me.get("workspace")]
    project_ws = project.get("workspace")
    if (project.get("id") != project_id or project_ws not in accessible
            or not re.fullmatch(r"ws_[0-9a-f]{32}", str(project_ws or ""))):
        raise ValueError("Project does not match the authenticated workspace")
    template = project.get("template")
    if template not in TEMPLATES:
        raise ValueError("Unsupported project template")
    value = {"version": 1, "endpoint": client.endpoint, "workspace": project_ws,
             "project": project_id, "template": template, "profile": "internal-small"}
    if template == HTTP:
        value['http'] = http_config(project.get('http'))
    try:
        # Exclusive creation also protects against a second process changing the target.
        with target.open("x") as f:
            yaml.safe_dump(value, f, sort_keys=False)
    except FileExistsError:
        if target.is_symlink() or not target.is_file():
            raise ValueError("pangea.yaml must be a regular file") from None
        try:
            existing = yaml.safe_load(target.read_text())
        except (ValueError, yaml.YAMLError):
            raise ValueError("Existing pangea.yaml needs review; it was not changed") from None
        if existing != value:
            raise ValueError("pangea.yaml targets a different configuration; use another directory or explicitly review it") from None
    return {"config": str(target.resolve()), "linked": True, "project": project_id,
            "workspace": project_ws, "template": template}


def retry_provision(client, directory, allow_lab=False):
    """Explicitly replay one failed creation; linking and deployment never do this."""
    target = directory / 'pangea.yaml'
    if target.is_symlink() or not target.is_file():
        raise ValueError('Recovery requires an existing regular pangea.yaml')
    original = target.read_bytes()
    try:
        config = yaml.safe_load(original)
    except yaml.YAMLError:
        raise ValueError('Existing pangea.yaml needs review; it was not changed') from None
    fields = {'version', 'endpoint', 'workspace', 'project', 'template', 'profile', 'http'}
    if (not isinstance(config, dict) or set(config) != fields
            or type(config['version']) is not int or config['version'] != 1
            or config['template'] != HTTP or config['profile'] != 'internal-small'
            or config['endpoint'] != client.endpoint
            or not re.fullmatch(r'prj_[0-9a-f]{32}', str(config['project']))):
        raise ValueError('Recovery requires the existing Dockerfile HTTP target and configuration')
    http = http_config(config['http'])
    me = client.call('/v1/me')
    if (me.get('workspace') != config['workspace'] or me.get('project') not in (None, config['project'])
            or not isinstance(me.get('scopes'), list) or any(not isinstance(s, str) for s in me['scopes'])
            or not {'read', 'deploy'} <= set(me['scopes'])):
        raise ValueError('Recovery requires current read/deploy authority for this workspace and project')
    # The project already occupies its slot. Recovery must not require a free new slot.
    require_http_capability(me, allow_lab, action='deploy')
    project = client.call('/v1/projects/' + config['project'])

    def matching(value):
        return (isinstance(value, dict) and value.get('id') == config['project']
                and value.get('workspace') == config['workspace'] and value.get('template') == HTTP
                and http_config(value.get('http')) == http)

    if not matching(project) or not re.fullmatch(r'[a-z][a-z0-9-]{1,39}', str(project.get('name'))):
        raise ValueError('Existing project ownership or immutable configuration differs')
    from .previews import RETRYABLE_PROVISION_ERRORS
    provision = project.get('provisioning')
    if (not isinstance(provision, dict) or provision.get('status') != 'failed'
            or not (provision.get('error_code') in RETRYABLE_PROVISION_ERRORS
                    or (provision.get('error_code') == 'REGISTRY_ACCESS_CLOSED'
                        and provision.get('phase') == 'registry/read-only'))
            or project.get('state') != 'new' or project.get('image') is not None
            or type(project.get('generation')) is not int or project['generation'] != 0):
        raise ValueError('Only failed initial preparation can be retried; closed or completed projects need review')
    if target.is_symlink() or not target.is_file() or target.read_bytes() != original:
        raise ValueError('pangea.yaml changed during recovery; no request sent')
    # The API transaction rechecks current identity, authority and cancellation.
    # A lost response is reconciled by GET, never an automatic second POST.
    result = client.call('/v1/projects', 'POST', {'name': project['name'], 'template': HTTP,
                         'profile': config['profile'], 'http': http})
    if not matching(result) or result.get('name') != project['name']:
        raise ValueError('Recovery response differs from the existing project; inspect before any retry')
    preparation = result.get('provisioning')
    if (not isinstance(preparation, dict) or preparation.get('status') not in ('pending', 'running', 'ready')
            or preparation.get('error_code') is not None):
        raise ValueError('Recovery was not confirmed; preserve this project and inspect its current preparation')
    return {'project': result['id'], 'workspace': result['workspace'],
            'provisioning': result.get('provisioning'), 'recovery_requested': True}


def parse_dotenv(text: str) -> dict[str, str]:
    """Parse chmod-600 .env content without reflecting secret values on error."""
    out: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export ") or stripped.startswith("export\t"):
            stripped = stripped[6:].lstrip()
        if "=" not in stripped:
            raise ValueError(f"Invalid .env syntax on line {lineno}: expected KEY=VALUE")
        name, rhs = stripped.split("=", 1)
        name = name.strip()
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", name):
            raise ValueError(f"Invalid secret name on line {lineno}")
        val = rhs.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            inner = val[1:-1]
            if quote == '"':
                inner = (
                    inner.replace("\\n", "\n")
                    .replace("\\r", "\r")
                    .replace("\\t", "\t")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
            out[name] = inner
        else:
            comment_idx = re.search(r"\s+#", rhs)
            clean_rhs = rhs[:comment_idx.start()] if comment_idx else rhs
            out[name] = clean_rhs.strip()
    return out


def _parse_env_pairs(pairs) -> dict[str, str]:
    out: dict[str, str] = {}
    for idx, pair in enumerate(pairs or (), start=1):
        if "=" not in pair:
            raise ValueError(f"Environment argument #{idx} must be in KEY=VALUE format")
        k, v = pair.split("=", 1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", k) or k == "PORT":
            raise ValueError(f"Invalid environment variable name in argument #{idx}")
        out[k] = v
    return out


def _parse_egress_proxy_specs(json_raw: str | None, pairs: list[str] | None) -> dict[str, dict] | None:
    if json_raw is not None and pairs:
        raise ValueError("Specify either --egress-proxies-json or --egress-proxy, not both")
    if json_raw is not None:
        parsed = json.loads(json_raw)
        if not isinstance(parsed, dict):
            raise ValueError("--egress-proxies-json must decode to a JSON object")
        return parsed
    if not pairs:
        return None
    out: dict[str, dict] = {}
    for idx, item in enumerate(pairs, start=1):
        if "=" not in item:
            raise ValueError(f"--egress-proxy #{idx} must be NAME=UPSTREAM:SECRET_KEY:HEADER[:PREFIX][:ENV_URL][:ENV_TOKEN]")
        name, rest = item.split("=", 1)
        scheme_idx = rest.find("://")
        if scheme_idx == -1:
            raise ValueError(f"--egress-proxy #{idx} upstream must be an https:// URL")
        c1 = rest.find(":", scheme_idx + 3)
        if c1 == -1:
            raise ValueError(f"--egress-proxy #{idx} must include :SECRET_KEY:HEADER")
        port_match = re.match(r"^\d+(?:/[^:]*)?", rest[c1 + 1:])
        if port_match and (c1 + 1 + port_match.end() == len(rest) or rest[c1 + 1 + port_match.end()] == ":"):
            c1 = rest.find(":", c1 + 1 + port_match.end())
            if c1 == -1:
                raise ValueError(f"--egress-proxy #{idx} must include :SECRET_KEY:HEADER")
        upstream = rest[:c1]
        parts = rest[c1 + 1:].split(":")
        if not 2 <= len(parts) <= 5:
            raise ValueError(f"--egress-proxy #{idx} must be NAME=UPSTREAM:SECRET_KEY:HEADER[:PREFIX][:ENV_URL][:ENV_TOKEN]")
        spec: dict[str, str] = {"upstream": upstream, "secret_key": parts[0], "header": parts[1]}
        if len(parts) > 2 and parts[2] != "":
            spec["prefix"] = parts[2]
        if len(parts) > 3 and parts[3] != "":
            spec["env_url"] = parts[3]
        if len(parts) > 4 and parts[4] != "":
            spec["env_token"] = parts[4]
        out[name] = spec
    return out


def _parse_session_file_pairs(pairs) -> dict[str, str]:
    out: dict[str, str] = {}
    total_bytes = 0
    for idx, pair in enumerate(pairs or (), start=1):
        if "=" not in pair:
            raise ValueError(f"File argument #{idx} must be in REL_PATH=LOCAL_PATH format")
        rel_path, raw_local = pair.split("=", 1)
        rel_path = rel_path.strip()
        if not rel_path or rel_path.startswith("/") or rel_path.endswith("/") or "\\" in rel_path or "\x00" in rel_path:
            raise ValueError(f"Invalid sandbox relative path in file argument #{idx}: {rel_path}")
        segments = rel_path.split("/")
        if any(seg in ("", ".", "..") for seg in segments):
            raise ValueError(f"Relative path cannot traverse directories in file argument #{idx}")
        if not raw_local.strip():
            raise ValueError(f"Missing local file path in file argument #{idx}")
        local_path = Path(raw_local.strip()).expanduser()
        if local_path.is_symlink() or not local_path.is_file():
            raise ValueError(f"Local session file must be a regular non-symlink file: {local_path}")
        raw_bytes = local_path.read_bytes()
        if b"\x00" in raw_bytes:
            raise ValueError(f"Local session file must be UTF-8 text without NUL bytes: {local_path}")
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Local session file must be valid UTF-8: {local_path}") from exc
        total_bytes += len(raw_bytes)
        if total_bytes > 512 * 1024:
            raise ValueError("Total session files exceed 512 KiB limit")
        out[rel_path] = text
    return out


def _resolve_session_target(client, project_arg: str | None = None, directory: Path | None = None) -> str:
    if str(getattr(client, "token", "") or "").startswith("pga_ses_"):
        if project_arg and re.fullmatch(r"prj_[0-9a-f]{32}", project_arg.strip()):
            return project_arg.strip()
        me = client.call("/v1/me")
        if isinstance(me, dict) and isinstance(me.get("project"), str) and re.fullmatch(r"prj_[0-9a-f]{32}", me["project"]):
            return me["project"]
    pid, _ = resolve_target_project(client, project_arg, None if project_arg else directory)
    return pid


def _load_private_dotenv(ef: Path) -> dict[str, str]:
    if ef.is_symlink() or not ef.is_file() or (ef.stat().st_mode & 0o077) or ef.stat().st_size > 131_072:
        raise ValueError("Env file must be a regular private file (chmod 600) up to 128 KiB")
    return parse_dotenv(ef.read_text(encoding="utf-8"))


def _collect_cli_secrets(args, *, required: bool = True) -> dict[str, str]:
    merged: dict[str, str] = {}
    if args.env_file is not None:
        merged.update(_load_private_dotenv(args.env_file))
    if args.stdin_json:
        raw = sys.stdin.read(131_073)
        if len(raw) > 131_072:
            raise ValueError("Standard input JSON exceeds 128 KiB bound")
        try:
            parsed = json.loads(raw)
        except ValueError:
            raise ValueError("Invalid JSON on standard input") from None
        if not isinstance(parsed, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in parsed.items()):
            raise ValueError("Standard input JSON must be a flat {KEY: VALUE} string map")
        merged.update(parsed)
    for idx, pair in enumerate(args.pairs or (), start=1):
        if "=" not in pair:
            raise ValueError(f"Secret argument #{idx} must be in KEY=VALUE format")
        k, v = pair.split("=", 1)
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", k):
            raise ValueError(f"Invalid secret name in argument #{idx}")
        merged[k] = v
    if required and not merged:
        raise ValueError("Specify secrets via KEY=VALUE, --env-file PATH, or --stdin-json")
    return merged


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    try:
        installed_version = version("pangea-cli")
    except PackageNotFoundError:
        installed_version = "source-checkout"
    parser.add_argument("--version", action="version", version="pangea-cli " + installed_version)
    parser.add_argument("--profile", default=None, help="Named CLI credential profile (or set PANGEA_PROFILE)")
    sub = parser.add_subparsers(dest="action", required=True)
    login = sub.add_parser("login")
    login.add_argument("--endpoint", default=None)
    login.add_argument("--token-file", type=Path, default=None)
    login.add_argument("--label", default=None)
    login.add_argument("--read-only", action="store_true")
    login.add_argument("--no-browser", action="store_true")
    login.add_argument("--start", action="store_true", help="Start browser approval and return immediately for agent chat")
    login.add_argument("--finish", action="store_true", help="Complete a pending `pangea login --start` session")
    login.add_argument("--wait", type=float, default=None, help="Seconds to wait for browser approval in --finish mode")
    login.add_argument("--force", action="store_true", help="Start a fresh login even if already signed in")
    init = sub.add_parser("init")
    init.add_argument("--name", required=True)
    init.add_argument("--template", choices=sorted(TEMPLATES), default=HTTP)
    init.add_argument("--directory", type=Path, default=Path("."))
    init.add_argument("--http-port", type=int)
    init.add_argument("--health-path")
    init.add_argument("--persistent-data", action=argparse.BooleanOptionalAction, default=None)
    init.add_argument("--storage-gib",type=int,help="Persistent /data allocation in GiB (1–256); requires --persistent-data")
    init.add_argument("--storage-class", choices=("longhorn", "longhorn-single", "local-path"), default=None, help="Persistent /data PVC storage class when --persistent-data is enabled (default: longhorn)")
    init.add_argument("--cpu-m", type=int, help="App CPU limit in millicores; requires --memory-mib (shared plans default to 250m CPU / 512 MiB when omitted)")
    init.add_argument("--memory-mib", type=int, help="App memory reservation/limit in MiB; requires --cpu-m (shared plans default to 250m CPU / 512 MiB when omitted)")
    init.add_argument("--scratch-mib", type=int, default=None, help="Web /tmp emptyDir scratch size in MiB (128–32768, default: 128)")
    init.add_argument("--rollout", choices=("recreate", "rolling"), default=None, help="Deployment rollout strategy (recreate or rolling; rolling requires --no-persistent-data)")
    init.add_argument("--no-sleep", action="store_true", dest="always_on", help="Disable automatic 1-hour idle sleep (keep HTTP app always-on)")
    init.add_argument("--allow-lab", action="store_true", help="Explicitly target the admitted disposable lab; never production availability")
    create_cmd = sub.add_parser("create", help="Create a new Dockerfile HTTP project (1h idle sleep enabled by default)")
    create_cmd.add_argument("project_name", nargs="?", default=None, help="Project name (or pass --name)")
    create_cmd.add_argument("--name", default=None, help="Project name (lowercase letters, digits, hyphens)")
    create_cmd.add_argument("--template", choices=sorted(TEMPLATES), default=HTTP)
    create_cmd.add_argument("--directory", type=Path, default=None, help="Optional directory in which to write pangea.yaml")
    create_cmd.add_argument("--http-port", type=int)
    create_cmd.add_argument("--health-path")
    create_cmd.add_argument("--persistent-data", action=argparse.BooleanOptionalAction, default=None)
    create_cmd.add_argument("--storage-gib", type=int, help="Persistent /data allocation in GiB (1–256); requires --persistent-data")
    create_cmd.add_argument("--storage-class", choices=("longhorn", "longhorn-single", "local-path"), default=None, help="Persistent /data PVC storage class when --persistent-data is enabled (default: longhorn)")
    create_cmd.add_argument("--cpu-m", type=int, help="App CPU limit in millicores; requires --memory-mib (shared plans default to 250m CPU / 512 MiB when omitted)")
    create_cmd.add_argument("--memory-mib", type=int, help="App memory reservation/limit in MiB; requires --cpu-m (shared plans default to 250m CPU / 512 MiB when omitted)")
    create_cmd.add_argument("--scratch-mib", type=int, default=None, help="Web /tmp emptyDir scratch size in MiB (128–32768, default: 128)")
    create_cmd.add_argument("--rollout", choices=("recreate", "rolling"), default=None, help="Deployment rollout strategy (recreate or rolling; rolling requires --no-persistent-data)")
    create_cmd.add_argument("--session-only", action="store_true", help="Create a session-only project (no web Deployment rollout; builds image for ephemeral sessions)")
    create_cmd.add_argument("--no-sleep", action="store_true", dest="always_on", help="Disable automatic 1-hour idle sleep (keep HTTP app always-on)")
    create_cmd.add_argument("--allow-lab", action="store_true", help="Explicitly target the admitted disposable lab")
    create_cmd.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    link = sub.add_parser("link", help="Link an existing owned project without creating another")
    link.add_argument("--project", required=True)
    link.add_argument("--directory", type=Path, default=Path("."))
    retry = sub.add_parser('retry-provision', help='Explicitly retry failed initial preparation of the linked app')
    retry.add_argument('--directory', type=Path, default=Path('.'))
    retry.add_argument('--allow-lab', action='store_true', help='Acknowledge an explicitly admitted disposable lab')
    deploy = sub.add_parser("deploy")
    deploy.add_argument("directory", nargs="?", type=Path, default=Path("."))
    deploy.add_argument("--project", default=None, help="Target project ID (prj_...) or name directly without pangea.yaml")
    deploy.add_argument("--image", default=None, help="Deploy a published project image reference (<registry>/pangea/<ws>/<pid>@sha256:<hex>) instead of uploading source")
    requests = deploy.add_mutually_exclusive_group()
    requests.add_argument("--request-key", default=None)
    requests.add_argument("--resume", action="store_true", help="Reuse the receipt for this exact source/image and project")
    deploy.add_argument("--dockerfile", default=None, help="Relative Dockerfile path inside directory (default: Dockerfile or pangea.yaml)")
    deploy.add_argument("--allow-lab", action="store_true", help="Acknowledge the workspace's lab-only generic HTTP capability")
    deploy.add_argument("--rebuild", action="store_true", help="Build fresh even when a recent identical source image exists")
    deploy.add_argument("--wait", type=int, nargs="?", const=300, default=0, metavar="SECONDS", help="Seconds to wait and stream build/deploy logs (0..3600)")
    deploy.add_argument("--skip-doctor", action="store_true", help="Skip automatic offline `pangea doctor` preflight before uploading source")
    deploy.add_argument("--strict-doctor", action="store_true", help="Abort deploy when `pangea doctor` reports warnings")
    image_cmd = sub.add_parser("image", help="Publish prebuilt OCI image archives to Pangea project registry")
    image_sub = image_cmd.add_subparsers(dest="image_action", required=True)
    image_pub = image_sub.add_parser("publish", help="Upload and publish an OCI archive (.tar) or local Docker image for a project")
    image_pub.add_argument("archive", nargs="?", default=None, type=Path, help="Path to OCI or docker-save archive (.tar); automatically normalized for Pangea")
    image_pub.add_argument("--from-docker", default=None, help="Export and publish a local Docker image tag directly (via docker save)")
    image_pub.add_argument("--platform", default="linux/amd64", choices=("linux/amd64", "linux/arm64"), help="Target platform when selecting from a multi-arch archive (default: linux/amd64)")
    image_pub.add_argument("--project", default=None, help="Target project ID (prj_...) or name")
    image_pub.add_argument("--directory", type=Path, default=Path("."), help="Directory containing pangea.yaml when --project is omitted")
    image_pub_req = image_pub.add_mutually_exclusive_group()
    image_pub_req.add_argument("--request-key", default=None, help="Optional 16–100 char idempotency key")
    image_pub_req.add_argument("--resume", action="store_true", help="Derive deterministic request key from project and archive digests")
    image_pub.add_argument("--wait", type=int, default=300, help="Seconds to poll if publication is already in progress (default: 300)")
    image_rcpt = image_sub.add_parser("receipt", help="Read an image publication receipt by request key")
    image_rcpt.add_argument("request_key", help="Image publication idempotency key")
    image_rcpt.add_argument("--project", default=None, help="Target project ID (prj_...) or name")
    image_rcpt.add_argument("--directory", type=Path, default=Path("."), help="Directory containing pangea.yaml when --project is omitted")
    for action in ("status", "view", "logs", "backup", "backups", "exports", "samples", "stop", "resume", "operations"):
        command = sub.add_parser(action)
        command.add_argument("--directory", type=Path, default=Path("."))
        command.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
        if action == "logs":
            command.add_argument("--component", default="web", help="Registered application component")
            command.add_argument("--tail", type=int, default=None, help="Return only the last N lines (1-500)")
            command.add_argument("--since", default=None, help="Filter logs since duration (e.g. 15m, 2h) or RFC3339 timestamp")
            command.add_argument("-p", "--previous", action="store_true", help="Read logs from the previous restarted/crashed container")
            command.add_argument("-f", "--follow", action="store_true", help="Stream new log lines until interrupted")
            command.add_argument("--raw", action="store_true", help="Print plain log text instead of JSON")
        if action in ("backup", "stop", "resume"):
            command.add_argument("--request-key")
    sub.add_parser("mcp", help="Run Model Context Protocol (MCP) server over stdio")
    export_cmd = sub.add_parser("export", help="Capture and download a consistent .tar.gz snapshot of persistent /data")
    export_cmd.add_argument("project_pos", nargs="?", default=None, metavar="project", help="Optional project ID (prj_...) or project name")
    export_cmd.add_argument("--project", default=None, help="Target project ID or name")
    export_cmd.add_argument("--directory", type=Path, default=Path("."), help="Directory containing pangea.yaml when project is omitted")
    export_cmd.add_argument("-o", "--output", type=Path, default=None, help="Output .tar.gz file path")
    export_cmd.add_argument("--request-key", default=None, help="Optional idempotency key")
    export_cmd.add_argument("--wait", type=int, default=300, help="Seconds to wait for export completion (default: 300)")
    export_cmd.add_argument("--json", action="store_true", help="Print JSON output")
    alias_cmd = sub.add_parser("alias", help="Manage custom <slug>.pangea.host public subdomain alias")
    alias_sub = alias_cmd.add_subparsers(dest="alias_action", required=True)
    alias_get = alias_sub.add_parser("get", help="Read current public alias for an HTTP project")
    alias_get.add_argument("project_pos", nargs="?", default=None, metavar="project", help="Optional project ID or name")
    alias_get.add_argument("--project", default=None, help="Target project ID or name")
    alias_get.add_argument("--directory", type=Path, default=Path("."))
    alias_get.add_argument("--json", action="store_true", help="Print JSON output")
    alias_set = alias_sub.add_parser("set", help="Assign or update <slug>.pangea.host alias")
    alias_set.add_argument("slug", help="Subdomain slug (e.g. my-app -> my-app.pangea.host)")
    alias_set.add_argument("--project", default=None, help="Target project ID or name")
    alias_set.add_argument("--directory", type=Path, default=Path("."))
    alias_set.add_argument("--request-key", default=None, help="Optional idempotency key")
    alias_set.add_argument("--json", action="store_true", help="Print JSON output")
    alias_del = alias_sub.add_parser("delete", help="Remove public <slug>.pangea.host alias")
    alias_del.add_argument("project_pos", nargs="?", default=None, metavar="project", help="Optional project ID or name")
    alias_del.add_argument("--project", default=None, help="Target project ID or name")
    alias_del.add_argument("--directory", type=Path, default=Path("."))
    alias_del.add_argument("--request-key", default=None, help="Optional idempotency key")
    alias_del.add_argument("--json", action="store_true", help="Print JSON output")
    domains_cmd = sub.add_parser("domains", help="Manage custom external domains with automatic HTTPS")
    domains_sub = domains_cmd.add_subparsers(dest="domains_action", required=True)
    dom_list = domains_sub.add_parser("list", help="List custom domains and DNS instructions for an HTTP project")
    dom_list.add_argument("project_pos", nargs="?", default=None, metavar="project", help="Optional project ID or name")
    dom_list.add_argument("--project", default=None, help="Target project ID or name")
    dom_list.add_argument("--directory", type=Path, default=Path("."))
    dom_list.add_argument("--json", action="store_true", help="Print JSON output")
    dom_add = domains_sub.add_parser("add", help="Register a custom domain and generate DNS TXT challenge")
    dom_add.add_argument("hostname", help="Custom domain hostname (e.g. app.yourdomain.com)")
    dom_add.add_argument("--project", default=None, help="Target project ID or name")
    dom_add.add_argument("--directory", type=Path, default=Path("."))
    dom_add.add_argument("--request-key", default=None, help="Optional idempotency key")
    dom_add.add_argument("--json", action="store_true", help="Print JSON output")
    dom_verify = domains_sub.add_parser("verify", help="Verify DNS records and activate HTTPS delivery for a custom domain")
    dom_verify.add_argument("hostname", help="Custom domain hostname to verify")
    dom_verify.add_argument("--project", default=None, help="Target project ID or name")
    dom_verify.add_argument("--directory", type=Path, default=Path("."))
    dom_verify.add_argument("--request-key", default=None, help="Optional idempotency key")
    dom_verify.add_argument("--json", action="store_true", help="Print JSON output")
    dom_rm = domains_sub.add_parser("remove", help="Remove a custom domain from an HTTP project")
    dom_rm.add_argument("hostname", help="Custom domain hostname to remove")
    dom_rm.add_argument("--project", default=None, help="Target project ID or name")
    dom_rm.add_argument("--directory", type=Path, default=Path("."))
    dom_rm.add_argument("--request-key", default=None, help="Optional idempotency key")
    dom_rm.add_argument("--json", action="store_true", help="Print JSON output")
    doctor = sub.add_parser("doctor", help="Validate Dockerfile, pangea.yaml, and source packaging locally offline")
    doctor.add_argument("directory", nargs="?", type=Path, default=Path("."))
    doctor.add_argument("--dockerfile", default=None, help="Relative Dockerfile path inside directory (default: Dockerfile or pangea.yaml)")
    guide_cmd = sub.add_parser("guide", help="Read offline Pangea capabilities, workflow, Shared AI, CI, and plan guides")
    guide_cmd.add_argument("topic", nargs="?", default="overview", help="Guide topic (default: overview; pass 'all' for all topics)")
    guide_cmd.add_argument("--json", action="store_true", help="Print JSON output")
    secrets_cmd = sub.add_parser("secrets", help="Manage encrypted runtime secrets for an HTTP project")
    secrets_sub = secrets_cmd.add_subparsers(dest="secrets_action", required=True)
    secrets_list = secrets_sub.add_parser("list", help="List secret names, timestamps, and hashes (never plaintext)")
    secrets_list.add_argument("--process", default=None, help="Filter secrets to a specific process (e.g. horizon or web)")
    secrets_list.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
    secrets_list.add_argument("--directory", type=Path, default=Path("."))
    secrets_set = secrets_sub.add_parser("set", help="Create or update encrypted runtime secrets")
    secrets_set.add_argument("pairs", nargs="*", metavar="KEY=VALUE", help="KEY=VALUE pairs (prefer --env-file or --stdin-json on multi-user hosts)")
    secrets_set.add_argument("--env-file", type=Path, default=None, help="Private chmod-600 .env file to import")
    secrets_set.add_argument("--stdin-json", action="store_true", help="Read flat {KEY: VALUE} JSON object from stdin")
    secrets_set.add_argument("--process", default=None, help="Scope secrets to a single process (e.g. horizon or web) instead of all processes")
    secrets_set.add_argument("--apply", action="store_true", help="Immediately roll out updated secrets on a running app without rebuilding")
    secrets_set.add_argument("--request-key", default=None, help="Optional idempotency key when --apply is set")
    secrets_set.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
    secrets_set.add_argument("--directory", type=Path, default=Path("."))
    secrets_unset = secrets_sub.add_parser("unset", help="Delete one or more runtime secrets")
    secrets_unset.add_argument("names", nargs="+", metavar="KEY", help="Secret variable name(s) to remove")
    secrets_unset.add_argument("--process", default=None, help="Target secrets scoped to a single process (e.g. horizon or web)")
    secrets_unset.add_argument("--apply", action="store_true", help="Immediately roll out secret removal on a running app without rebuilding")
    secrets_unset.add_argument("--request-key", default=None, help="Optional idempotency key when --apply is set")
    secrets_unset.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
    secrets_unset.add_argument("--directory", type=Path, default=Path("."))
    ss_cmd = sub.add_parser("secret-sets", help="Manage workspace-scoped encrypted secret sets shared across apps and previews")
    ss_sub = ss_cmd.add_subparsers(dest="secret_sets_action", required=True)
    ss_list = ss_sub.add_parser("list", help="List workspace secret sets and attached projects (never plaintext)")
    ss_list.add_argument("--workspace", default=None, help="Target workspace ID (ws_...)")
    ss_get = ss_sub.add_parser("get", help="Inspect one workspace secret set (key names, hashes, and attached projects)")
    ss_get.add_argument("name", help="Secret set name (lowercase letters, digits, hyphens)")
    ss_get.add_argument("--workspace", default=None, help="Target workspace ID (ws_...)")
    ss_set = ss_sub.add_parser("set", help="Create or update a workspace secret set")
    ss_set.add_argument("name", help="Secret set name (lowercase letters, digits, hyphens)")
    ss_set.add_argument("pairs", nargs="*", metavar="KEY=VALUE", help="KEY=VALUE pairs (prefer --env-file or --stdin-json on multi-user hosts)")
    ss_set.add_argument("--env-file", type=Path, default=None, help="Private chmod-600 .env file to import")
    ss_set.add_argument("--stdin-json", action="store_true", help="Read flat {KEY: VALUE} JSON object from stdin")
    ss_set.add_argument("--replace", action="store_true", help="Replace all entries in the secret set instead of merging")
    ss_set.add_argument("--description", default=None, help="Optional single-line description")
    ss_set.add_argument("--allow-repo", type=int, action="append", default=None, dest="allow_repos", help="GitHub numeric repository ID allowed to inherit this set in CI (repeatable)")
    ss_set.add_argument("--clear-allow-repos", action="store_true", help="Clear allowed CI repository IDs on this secret set")
    ss_set.add_argument("--allow-pr", action=argparse.BooleanOptionalAction, default=None, help="Allow pull-request previews from allowed repositories to inherit this set")
    ss_set.add_argument("--workspace", default=None, help="Target workspace ID (ws_...)")
    ss_set.add_argument("--apply", action="store_true", help="Trigger rolling secret rollout across ready attached projects")
    ss_set.add_argument("--request-key", default=None, help="Optional idempotency key when --apply is set")
    ss_unset = ss_sub.add_parser("unset", help="Remove one or more keys from a workspace secret set")
    ss_unset.add_argument("name", help="Secret set name")
    ss_unset.add_argument("keys", nargs="+", metavar="KEY", help="Secret variable name(s) to remove")
    ss_unset.add_argument("--workspace", default=None, help="Target workspace ID (ws_...)")
    ss_unset.add_argument("--apply", action="store_true", help="Trigger rolling secret rollout across ready attached projects")
    ss_unset.add_argument("--request-key", default=None, help="Optional idempotency key when --apply is set")
    ss_apply = ss_sub.add_parser("apply", help="Roll out a secret set's current entries to ready attached projects")
    ss_apply.add_argument("name", help="Secret set name")
    ss_apply.add_argument("--workspace", default=None, help="Target workspace ID (ws_...)")
    ss_apply.add_argument("--request-key", default=None, help="Optional idempotency key")
    ss_del = ss_sub.add_parser("delete", help="Delete a workspace secret set")
    ss_del.add_argument("name", help="Secret set name")
    ss_del.add_argument("--workspace", default=None, help="Target workspace ID (ws_...)")
    ss_del.add_argument("--force", action="store_true", help="Detach from projects before deleting")
    ss_att = ss_sub.add_parser("attach", help="Attach one or more secret sets to an HTTP project")
    ss_att.add_argument("names", nargs="+", metavar="SET_NAME", help="Secret set name(s) in merge precedence order")
    ss_att.add_argument("--replace", action="store_true", help="Replace existing attached sets on the project instead of appending")
    ss_att.add_argument("--apply", action="store_true", help="Roll out updated secrets on a ready project without rebuilding")
    ss_att.add_argument("--request-key", default=None, help="Optional idempotency key when --apply is set")
    ss_att.add_argument("--project", default=None, help="Target project ID or name directly without pangea.yaml")
    ss_att.add_argument("--directory", type=Path, default=Path("."))
    ss_det = ss_sub.add_parser("detach", help="Detach one or more secret sets from an HTTP project")
    ss_det.add_argument("names", nargs="+", metavar="SET_NAME", help="Secret set name(s) to detach")
    ss_det.add_argument("--apply", action="store_true", help="Roll out updated secrets on a ready project without rebuilding")
    ss_det.add_argument("--request-key", default=None, help="Optional idempotency key when --apply is set")
    ss_det.add_argument("--project", default=None, help="Target project ID or name directly without pangea.yaml")
    ss_det.add_argument("--directory", type=Path, default=Path("."))
    ai_cmd = sub.add_parser("ai", help="Manage self-service Shared AI (LLM & Speech) access for an HTTP project")
    ai_sub = ai_cmd.add_subparsers(dest="ai_action", required=True)
    ai_status = ai_sub.add_parser("status", help="Inspect Shared AI eligibility and runtime endpoints for a project")
    ai_status.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
    ai_status.add_argument("--directory", type=Path, default=Path("."))
    ai_status.add_argument("--json", action="store_true", help="Print JSON output")
    ai_enable = ai_sub.add_parser("enable", help="Enable Shared AI (LLM & Speech) and inject PANGEA_LLM_*/PANGEA_SPEECH_* env vars")
    ai_enable.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
    ai_enable.add_argument("--directory", type=Path, default=Path("."))
    ai_enable.add_argument("--rotate", action="store_true", help="Rotate the project's Shared AI bearer token")
    ai_enable.add_argument("--no-apply", action="store_true", help="Persist Shared AI binding without triggering an immediate rollout on a live app")
    ai_enable.add_argument("--request-key", default=None, help="Optional idempotency key when applying to a live app")
    ai_enable.add_argument("--json", action="store_true", help="Print JSON output")
    ai_disable = ai_sub.add_parser("disable", help="Disable Shared AI (LLM & Speech) for a project")
    ai_disable.add_argument("--project", default=None, help="Target project ID directly without pangea.yaml")
    ai_disable.add_argument("--directory", type=Path, default=Path("."))
    ai_disable.add_argument("--no-apply", action="store_true", help="Disable without immediately restarting a live app")
    ai_disable.add_argument("--request-key", default=None, help="Optional idempotency key when applying to a live app")
    ai_disable.add_argument("--json", action="store_true", help="Print JSON output")
    delete_cmd = sub.add_parser("delete", help="Stop and permanently purge an HTTP app or preview")
    delete_cmd.add_argument("--project", default=None, help="Target project ID (prj_...) directly without pangea.yaml")
    delete_cmd.add_argument("--directory", type=Path, default=Path("."))
    delete_cmd.add_argument("--no-stop", action="store_true", help="Require project to already be stopped instead of stopping first")
    delete_cmd.add_argument("--confirm-data-loss", action="store_true", help="Confirm permanent deletion of persistent /data and backups (owner-only; Redis/autoscaling remain blocked)")
    delete_cmd.add_argument("--retry", action="store_true", help="Explicitly retry a stalled deletion in attention/blocked state or purge an attention-state stateless project (owner-only)")
    delete_cmd.add_argument("--wait", type=int, default=900, help="Seconds to wait for stop and deletion confirmation (default: 900)")
    rename_cmd = sub.add_parser("rename", help="Rename a project without changing its ID, URLs, custom domains, or running containers")
    rename_cmd.add_argument("new_name", help="New project name (2-40 lowercase letters, digits, or hyphens starting with a letter)")
    rename_cmd.add_argument("--project", default=None, help="Target project ID (prj_...) or current project name")
    rename_cmd.add_argument("--directory", type=Path, default=Path("."))
    repo_cmd = sub.add_parser("repository", help="Link or unlink an existing app project's GitHub repository for App Group grouping")
    repo_sub = repo_cmd.add_subparsers(dest="repository_action", required=True)
    repo_set = repo_sub.add_parser("set", help="Bind an existing app project to a numeric GitHub repository ID")
    repo_set.add_argument("repository_id", type=int, help="Numeric GitHub repository ID (> 0)")
    repo_set.add_argument("--project", default=None, help="Target project ID (prj_...) or current project name (omit when directory has pangea.yaml)")
    repo_set.add_argument("--directory", type=Path, default=Path("."))
    repo_clear = repo_sub.add_parser("clear", help="Remove the GitHub repository link from an existing app project")
    repo_clear.add_argument("--project", default=None, help="Target project ID (prj_...) or current project name (omit when directory has pangea.yaml)")
    repo_clear.add_argument("--directory", type=Path, default=Path("."))
    res_cmd = sub.add_parser("resources", help="Inspect or configure HTTP web CPU, memory, and /tmp scratch storage via the Agent API")
    res_sub = res_cmd.add_subparsers(dest="resources_action", required=True)
    res_get = res_sub.add_parser("get", help="Read current web resources, scratch_mib, workspace reservation, and Kubernetes sync state")
    res_get.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    res_get.add_argument("--directory", type=Path, default=Path("."))
    res_get.add_argument("--json", action="store_true")
    res_set = res_sub.add_parser("set", help="Update web CPU, memory, /tmp scratch storage, and/or runtime class in-place")
    res_set.add_argument("--cpu-m", type=int, default=None, help="Web CPU limit/request in millicores (50–32000)")
    res_set.add_argument("--memory-mib", type=int, default=None, help="Web memory limit/request in MiB (64–65536)")
    res_set.add_argument("--scratch-mib", type=int, default=None, help="Web /tmp emptyDir sizeLimit in MiB (128–32768)")
    res_set.add_argument("--runtime-class", choices=["gvisor", "runc"], default=None, help="Pod runtime class ('gvisor' default, or 'runc' for trusted workspaces)")
    res_set.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    res_set.add_argument("--directory", type=Path, default=Path("."))
    res_set.add_argument("--wait", type=int, default=60, help="Seconds to wait for Kubernetes reconciliation (0 to skip, default: 60)")
    res_set.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
    res_set.add_argument("--json", action="store_true")
    auto_cmd = sub.add_parser("autoscaling", help="Inspect or configure HTTP horizontal autoscaling via the Agent API")
    auto_sub = auto_cmd.add_subparsers(dest="autoscaling_action", required=True)
    auto_get = auto_sub.add_parser("get", help="Read current autoscaling configuration, eligibility, and Kubernetes sync state")
    auto_get.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    auto_get.add_argument("--directory", type=Path, default=Path("."))
    auto_get.add_argument("--json", action="store_true")
    auto_set = auto_sub.add_parser("set", help="Enable or update HTTP autoscaling bounds (1-64 replicas) and CPU target (20-90%%)")
    auto_set.add_argument("--min", dest="min_replicas", type=int, required=True, help="Minimum replicas (1-64)")
    auto_set.add_argument("--max", dest="max_replicas", type=int, required=True, help="Maximum replicas (1-64)")
    auto_set.add_argument("--target-cpu", dest="target_cpu_percent", type=int, default=60, help="Target average CPU utilization %% (20-90, default: 60)")
    auto_set.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    auto_set.add_argument("--directory", type=Path, default=Path("."))
    auto_set.add_argument("--wait", type=int, default=60, help="Seconds to wait for Kubernetes reconciliation (0 to skip, default: 60)")
    auto_set.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
    auto_set.add_argument("--json", action="store_true")
    auto_del = auto_sub.add_parser("delete", help="Disable horizontal autoscaling (on a running app, scale down to min=1, max=1 first)")
    auto_del.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    auto_del.add_argument("--directory", type=Path, default=Path("."))
    auto_del.add_argument("--wait", type=int, default=60, help="Seconds to wait for Kubernetes reconciliation (0 to skip, default: 60)")
    auto_del.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
    auto_del.add_argument("--json", action="store_true")
    pg_cmd = sub.add_parser("postgres", help="Inspect, enable, resize, or disable self-service Managed PostgreSQL (Mini+)")
    pg_sub = pg_cmd.add_subparsers(dest="postgres_action", required=True)
    pg_get = pg_sub.add_parser("get", help="Read Managed PostgreSQL eligibility, spec, endpoint host, injected env names, and sync state")
    pg_get.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    pg_get.add_argument("--directory", type=Path, default=Path("."))
    pg_get.add_argument("--json", action="store_true")
    pg_enable = pg_sub.add_parser("enable", help="Enable or resize isolated CloudNativePG PostgreSQL 17 for a stateless rolling project (Mini+)")
    pg_enable.add_argument("--cpu-m", dest="cpu_m", type=int, default=None, help="PostgreSQL CPU in millicores (250-8000, default: 500)")
    pg_enable.add_argument("--memory-mib", dest="memory_mib", type=int, default=None, help="PostgreSQL memory in MiB (256-16384, default: 512)")
    pg_enable.add_argument("--storage-gib", dest="storage_gib", type=int, default=None, help="PostgreSQL PVC size in GiB (1-256, default: 2)")
    pg_enable.add_argument("--storage-class", dest="storage_class", choices=("longhorn", "longhorn-single"), default=None, help="PostgreSQL Longhorn storage class (default: longhorn)")
    pg_enable.add_argument("--no-inject-database-url", action="store_true", help="Do not inject reserved DATABASE_URL (still injects PGHOST/PGUSER/PGPASSWORD/PANGEA_POSTGRES_CA_PEM)")
    pg_enable.add_argument("--apply", dest="apply_rollout", action="store_true", default=True, help="Immediately re-roll running stateless Web/workers to receive credentials (default)")
    pg_enable.add_argument("--no-apply", dest="apply_rollout", action="store_false", help="Provision database without triggering a live rollout immediately")
    pg_enable.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    pg_enable.add_argument("--directory", type=Path, default=Path("."))
    pg_enable.add_argument("--wait", type=int, default=180, help="Seconds to wait for Kubernetes and credential readiness (0 to skip, default: 180)")
    pg_enable.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
    pg_enable.add_argument("--json", action="store_true")
    pg_disable = pg_sub.add_parser("disable", help="Permanently delete a project's Managed PostgreSQL cluster and data (owner-only)")
    pg_disable.add_argument("--confirm-data-loss", action="store_true", required=True, help="Confirm permanent destruction of the Managed PostgreSQL database and volume")
    pg_disable.add_argument("--apply", dest="apply_rollout", action="store_true", default=True, help="Re-roll running workloads after clearing credentials (default)")
    pg_disable.add_argument("--no-apply", dest="apply_rollout", action="store_false", help="Remove database without triggering an immediate rollout")
    pg_disable.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    pg_disable.add_argument("--directory", type=Path, default=Path("."))
    pg_disable.add_argument("--wait", type=int, default=180, help="Seconds to wait for namespace and volume cleanup (0 to skip, default: 180)")
    pg_disable.add_argument("--no-wait", action="store_true", help="Return immediately after queueing deletion")
    pg_disable.add_argument("--json", action="store_true")
    redis_cmd = sub.add_parser("redis", help="Inspect, enable, resize, or disable isolated Managed Redis (Mini+)")
    redis_sub = redis_cmd.add_subparsers(dest="redis_action", required=True)
    for act_name, act_help in (
        ("status", "Read Managed Redis eligibility, spec, TLS endpoint host, injected env names, and sync state"),
        ("get", "Alias for `status`"),
    ):
        r_status = redis_sub.add_parser(act_name, help=act_help)
        r_status.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
        r_status.add_argument("--directory", type=Path, default=Path("."))
        r_status.add_argument("--json", action="store_true")
    for act_name, act_help in (
        ("enable", "Enable isolated gVisor+TLS Managed Redis for a stateless rolling project (Mini+)"),
        ("update", "Resize or update isolated Managed Redis configuration for a project (Mini+)"),
    ):
        r_en = redis_sub.add_parser(act_name, help=act_help)
        r_en.add_argument("--cpu-m", dest="cpu_m", type=int, default=None, help="Redis CPU in millicores (250-4000, default: 250)")
        r_en.add_argument("--memory-mib", dest="memory_mib", type=int, default=None, help="Redis container memory in MiB (256-8192, default: 512)")
        r_en.add_argument("--maxmemory-mib", dest="maxmemory_mib", type=int, default=None, help="Redis maxmemory in MiB (64..memory_mib//2, default: memory_mib//2)")
        r_en.add_argument("--storage-gib", dest="storage_gib", type=int, default=None, help="Redis PVC size in GiB (1-256, default: 1)")
        r_en.add_argument("--storage-class", dest="storage_class", choices=("longhorn", "longhorn-single"), default=None, help="Redis Longhorn storage class (default: longhorn)")
        r_en.add_argument("--maxmemory-policy", dest="maxmemory_policy", choices=("noeviction", "allkeys-lru", "volatile-lru", "allkeys-lfu", "volatile-lfu"), default=None, help="Redis eviction policy (default: noeviction)")
        r_en.add_argument("--no-inject-redis-url", action="store_true", help="Do not inject reserved REDIS_URL (still injects REDIS_HOST/PORT/USERNAME/PASSWORD/PANGEA_REDIS_CA_PEM)")
        r_en.add_argument("--apply", dest="apply_rollout", action="store_true", default=True, help="Immediately re-roll running stateless Web/workers to receive credentials (default)")
        r_en.add_argument("--no-apply", dest="apply_rollout", action="store_false", help="Provision Redis without triggering a live rollout immediately")
        r_en.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
        r_en.add_argument("--directory", type=Path, default=Path("."))
        r_en.add_argument("--wait", type=int, default=180, help="Seconds to wait for Redis and credential readiness (0 to skip, default: 180)")
        r_en.add_argument("--wait-timeout", dest="wait_timeout", type=int, default=None, help="Alias for --wait")
        r_en.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
        r_en.add_argument("--json", action="store_true")
    r_dis = redis_sub.add_parser("disable", help="Permanently delete a project's Managed Redis instance and AOF volume (owner-only)")
    r_dis.add_argument("--confirm-data-loss", action="store_true", required=True, help="Confirm permanent destruction of the Managed Redis AOF volume")
    r_dis.add_argument("--apply", dest="apply_rollout", action="store_true", default=True, help="Re-roll running workloads after clearing credentials (default)")
    r_dis.add_argument("--no-apply", dest="apply_rollout", action="store_false", help="Remove Redis without triggering an immediate rollout")
    r_dis.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    r_dis.add_argument("--directory", type=Path, default=Path("."))
    r_dis.add_argument("--wait", type=int, default=180, help="Seconds to wait for namespace and volume cleanup (0 to skip, default: 180)")
    r_dis.add_argument("--wait-timeout", dest="wait_timeout", type=int, default=None, help="Alias for --wait")
    r_dis.add_argument("--no-wait", action="store_true", help="Return immediately after queueing deletion")
    r_dis.add_argument("--json", action="store_true")
    sleep_cmd = sub.add_parser("sleep", help="Inspect or change per-project idle-sleep / always-on hosting mode")
    sleep_sub = sleep_cmd.add_subparsers(dest="sleep_action", required=True)
    for act_name, act_help in (
        ("status", "Read current idle-sleep mode, always-on eligibility, and sync status"),
        ("get", "Alias for `status`"),
    ):
        s_get = sleep_sub.add_parser(act_name, help=act_help)
        s_get.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
        s_get.add_argument("--directory", type=Path, default=Path("."))
        s_get.add_argument("--json", action="store_true")
    for act_name, act_help in (
        ("disable", "Disable idle-sleep and graduate an existing project in-place to always-on (Mini+)"),
        ("enable", "Enable idle-sleep for an eligible single-instance HTTP project"),
    ):
        s_set = sleep_sub.add_parser(act_name, help=act_help)
        s_set.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
        s_set.add_argument("--directory", type=Path, default=Path("."))
        s_set.add_argument("--wait", type=int, default=60, help="Seconds to wait for idle-sleep transition convergence (0 to skip, default: 60)")
        s_set.add_argument("--no-wait", action="store_true", help="Return immediately without waiting for KEDA cleanup/enrollment")
        s_set.add_argument("--json", action="store_true")
    proc_cmd = sub.add_parser("processes", help="Inspect or configure background worker processes (up to 12 x 32 replicas) via the Agent API")
    proc_sub = proc_cmd.add_subparsers(dest="processes_action", required=True)
    proc_get = proc_sub.add_parser("get", help="Read current background processes, limits, eligibility, and Kubernetes sync state")
    proc_get.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    proc_get.add_argument("--directory", type=Path, default=Path("."))
    proc_get.add_argument("--json", action="store_true")
    proc_set = proc_sub.add_parser("set", help="Declare or update background processes from a JSON file")
    proc_set.add_argument("--file", type=Path, required=True, help="JSON file mapping process names to specs (or {\"processes\": ...})")
    proc_set.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    proc_set.add_argument("--directory", type=Path, default=Path("."))
    proc_set.add_argument("--wait", type=int, default=60, help="Seconds to wait for Kubernetes reconciliation (0 to skip, default: 60)")
    proc_set.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
    proc_set.add_argument("--json", action="store_true")
    proc_del = proc_sub.add_parser("delete", help="Remove one named background process or clear all background processes")
    proc_del.add_argument("--name", default=None, help="Remove a single configured background process by name")
    proc_del.add_argument("--all", action="store_true", help="Remove all background processes")
    proc_del.add_argument("--project", default=None, help="Target project ID (prj_...) or name (omit when directory has pangea.yaml)")
    proc_del.add_argument("--directory", type=Path, default=Path("."))
    proc_del.add_argument("--wait", type=int, default=60, help="Seconds to wait for Kubernetes reconciliation (0 to skip, default: 60)")
    proc_del.add_argument("--no-wait", action="store_true", help="Return immediately after queueing reconciliation")
    proc_del.add_argument("--json", action="store_true")
    ses_cmd = sub.add_parser("sessions", help="Manage ephemeral isolated agent sessions, warm pools, and project session tokens")
    ses_sub = ses_cmd.add_subparsers(dest="sessions_action", required=True)
    ses_pool_cmd = ses_sub.add_parser("pool", help="Inspect or configure per-project SandboxTemplate and SandboxWarmPool settings")
    ses_pool_sub = ses_pool_cmd.add_subparsers(dest="sessions_pool_action", required=True)
    ses_pool_get = ses_pool_sub.add_parser("get", help="Read current session pool configuration and warm-pool sync status")
    ses_pool_get.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_pool_get.add_argument("--directory", type=Path, default=Path("."))
    ses_pool_get.add_argument("--json", action="store_true")
    ses_pool_set = ses_pool_sub.add_parser("set", help="Enable or update ephemeral session pool and warm replicas")
    ses_pool_enable = ses_pool_set.add_mutually_exclusive_group()
    ses_pool_enable.add_argument("--enabled", dest="enabled", action="store_true", default=True, help="Enable ephemeral sessions (default)")
    ses_pool_enable.add_argument("--disabled", dest="enabled", action="store_false", help="Disable ephemeral sessions")
    ses_pool_set.add_argument("--warm-replicas", type=int, default=0, help="Pre-warmed Standby Pod count (0..16, default: 0)")
    ses_pool_set.add_argument("--max-concurrent", type=int, default=4, help="Max concurrent sessions per project (1..32, default: 4)")
    ses_pool_set.add_argument("--cpu-m", type=int, default=500, help="Default session CPU limit in millicores (50..8000, default: 500)")
    ses_pool_set.add_argument("--memory-mib", type=int, default=1024, help="Default session memory limit in MiB (64..16384, default: 1024)")
    ses_pool_set.add_argument("--scratch-mib", type=int, default=512, help="/tmp emptyDir scratch size in MiB (128..32768, default: 512)")
    ses_pool_set.add_argument("--idle-ttl", type=int, default=900, help="Default idle TTL in seconds (60..86400, default: 900)")
    ses_pool_set.add_argument("--max-ttl", type=int, default=7200, help="Absolute max session TTL in seconds (60..86400, default: 7200)")
    ses_pool_secrets = ses_pool_set.add_mutually_exclusive_group()
    ses_pool_secrets.add_argument("--inherit-secrets", dest="inherit_secrets", action="store_true", default=False, help="Inject project app secrets into session pods")
    ses_pool_secrets.add_argument("--no-inherit-secrets", dest="inherit_secrets", action="store_false", help="Do not inject project app secrets (default)")
    ses_pool_set.add_argument("--allowed-secret-keys", nargs="+", action="extend", default=[], help="Restrict inherited app secrets to specific uppercase key names")
    ses_pool_set.add_argument("--exec-mode", choices=("http", "builtin"), default="http", help="Sandbox exec mode: 'http' (default) or 'builtin' (injected pangea-execd)")
    ses_pool_set.add_argument("--egress-proxies-json", default=None, help="JSON object mapping egress proxy route names to route specs")
    ses_pool_set.add_argument("--egress-proxy", action="append", default=[], metavar="NAME=UPSTREAM:SECRET_KEY:HEADER[:PREFIX][:ENV_URL][:ENV_TOKEN]", help="Configure an outbound credential-injecting egress proxy route")
    ses_pool_set.add_argument("--no-wait", action="store_true", help="Return immediately after queueing pool sync")
    ses_pool_set.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_pool_set.add_argument("--directory", type=Path, default=Path("."))
    ses_pool_set.add_argument("--json", action="store_true")
    ses_pool_del = ses_pool_sub.add_parser("delete", help="Disable the project session pool and scale warm replicas to 0")
    ses_pool_del.add_argument("--no-wait", action="store_true", help="Return immediately after queueing pool disable")
    ses_pool_del.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_pool_del.add_argument("--directory", type=Path, default=Path("."))
    ses_pool_del.add_argument("--json", action="store_true")
    ses_create = ses_sub.add_parser("create", help="Start a new isolated ephemeral agent session")
    ses_create.add_argument("--env", action="append", default=[], metavar="KEY=VAL", help="Session-specific environment variable (forces cold start)")
    ses_create.add_argument("--file", action="append", default=[], metavar="REL_PATH=LOCAL_PATH", help="Mount local UTF-8 file read-only at /run/pangea-session/files/<REL_PATH> (forces cold start)")
    ses_create.add_argument("--idle-ttl", type=int, default=None, help="Initial idle TTL in seconds (60..86400)")
    ses_create.add_argument("--max-ttl", type=int, default=None, help="Hard lifetime cap in seconds (60..86400)")
    ses_create.add_argument("--cpu-m", type=int, default=None, help="Override CPU allocation in millicores (requires --memory-mib; forces cold start)")
    ses_create.add_argument("--memory-mib", type=int, default=None, help="Override memory allocation in MiB (requires --cpu-m; forces cold start)")
    ses_create.add_argument("--idempotency-key", default=None, help="Optional idempotency key for safe retries")
    ses_create.add_argument("--no-wait", action="store_true", help="Return immediately with 202 status instead of waiting for readiness")
    ses_create.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_create.add_argument("--directory", type=Path, default=Path("."))
    ses_create.add_argument("--json", action="store_true")
    ses_list = ses_sub.add_parser("list", help="List sessions for a project")
    ses_list.add_argument("--all", action="store_true", help="Include terminated/expired/failed sessions")
    ses_list.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_list.add_argument("--directory", type=Path, default=Path("."))
    ses_list.add_argument("--json", action="store_true")
    ses_get = ses_sub.add_parser("get", help="Inspect one session (includes a fresh Scoped-Token v2 if ready)")
    ses_get.add_argument("session_id", help="Session ID (ses_...)")
    ses_get.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_get.add_argument("--directory", type=Path, default=Path("."))
    ses_get.add_argument("--json", action="store_true")
    ses_touch = ses_sub.add_parser("touch", help="Extend an active session's idle expiry")
    ses_touch.add_argument("session_id", help="Session ID (ses_...)")
    ses_touch.add_argument("--extend-seconds", type=int, default=None, help="Idle extension in seconds (60..86400)")
    ses_touch.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_touch.add_argument("--directory", type=Path, default=Path("."))
    ses_touch.add_argument("--json", action="store_true")
    ses_pause = ses_sub.add_parser("pause", help="Snapshot /tmp paths of a builtin session to S3 and release its Pod")
    ses_pause.add_argument("session_id", help="Session ID (ses_...)")
    ses_pause.add_argument("--paths", nargs="+", action="extend", default=None, metavar="PATH", help="POSIX paths under /tmp to include in snapshot (default: /tmp)")
    ses_pause.add_argument("--ttl-days", type=int, default=None, help="Snapshot retention TTL in days (1..30, default: 14)")
    ses_pause.add_argument("--no-wait", action="store_true", help="Return immediately with 202 status instead of waiting for snapshot completion")
    ses_pause.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_pause.add_argument("--directory", type=Path, default=Path("."))
    ses_pause.add_argument("--json", action="store_true")
    ses_resume = ses_sub.add_parser("resume", help="Restore a paused session into a fresh Sandbox and unpack its snapshot")
    ses_resume.add_argument("session_id", help="Session ID (ses_...)")
    ses_resume.add_argument("--idle-ttl", type=int, default=None, help="New idle TTL in seconds (60..86400)")
    ses_resume.add_argument("--max-ttl", type=int, default=None, help="New hard lifetime cap in seconds (60..86400)")
    ses_resume.add_argument("--no-wait", action="store_true", help="Return immediately with 202 status instead of waiting for resume completion")
    ses_resume.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_resume.add_argument("--directory", type=Path, default=Path("."))
    ses_resume.add_argument("--json", action="store_true")
    ses_del = ses_sub.add_parser("delete", help="Terminate an active session and delete its Sandbox/Secret")
    ses_del.add_argument("session_id", help="Session ID (ses_...)")
    ses_del.add_argument("--no-wait", action="store_true", help="Return immediately after queueing termination")
    ses_del.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_del.add_argument("--directory", type=Path, default=Path("."))
    ses_del.add_argument("--json", action="store_true")
    ses_tok_cmd = ses_sub.add_parser("token", help="Manage least-privilege project session tokens (pga_ses_...)")
    ses_tok_sub = ses_tok_cmd.add_subparsers(dest="sessions_token_action", required=True)
    ses_tok_create = ses_tok_sub.add_parser("create", help="Issue a project-scoped pga_ses_ token for client apps")
    ses_tok_create.add_argument("--label", required=True, help="Human-readable label for the token")
    ses_tok_create.add_argument("--ttl-days", type=int, default=30, help="Token validity in days (1..90, default: 30)")
    ses_tok_create.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_tok_create.add_argument("--directory", type=Path, default=Path("."))
    ses_tok_create.add_argument("--json", action="store_true")
    ses_tok_list = ses_tok_sub.add_parser("list", help="List project session token metadata (never plaintext)")
    ses_tok_list.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_tok_list.add_argument("--directory", type=Path, default=Path("."))
    ses_tok_list.add_argument("--json", action="store_true")
    ses_tok_rev = ses_tok_sub.add_parser("revoke", help="Revoke a project session token immediately")
    ses_tok_rev.add_argument("token_id", help="Token ID (stok_...)")
    ses_tok_rev.add_argument("-p", "--project", default=None, help="Target project ID (prj_...) or name")
    ses_tok_rev.add_argument("--directory", type=Path, default=Path("."))
    ses_tok_rev.add_argument("--json", action="store_true")
    preview_cmd = sub.add_parser("preview", help="Create, update, or tear down stateless PR preview environments")
    preview_sub = preview_cmd.add_subparsers(dest="preview_action", required=True)
    prev_up = preview_sub.add_parser("up", help="Idempotently create or update a PR preview environment")
    prev_up.add_argument("--pr", type=int, required=True, help="Pull request number (1..9999999)")
    prev_up.add_argument("--directory", type=Path, default=Path("."), help="Application source directory")
    prev_up.add_argument("--name", default=None, help="Explicit preview project name override")
    prev_up.add_argument("--base-name", default=None, help="Base name for {base}-pr-{pr} when not inheriting from a base project")
    prev_up.add_argument("--name-template", default=None, help="Project name template (default: '{base}-pr-{pr}')")
    prev_up.add_argument("--clone-from", default=None, help="Base project ID (prj_...) to inherit HTTP, sleep pool, and repo link from")
    prev_up.add_argument("--dockerfile", default=None, help="Relative Dockerfile path inside directory (default: Dockerfile or pangea.yaml)")
    prev_up.add_argument("--http-port", type=int, default=None, help="Container HTTP port override")
    prev_up.add_argument("--health-path", default=None, help="Readiness probe path override")
    prev_up.add_argument("--rollout", choices=["recreate", "rolling"], default=None, help="HTTP rollout strategy override")
    prev_up.add_argument("--cpu-m", type=int, default=None, help="CPU limit override in millicores (requires --memory-mib)")
    prev_up.add_argument("--memory-mib", type=int, default=None, help="Memory limit override in MiB (requires --cpu-m)")
    prev_up.add_argument("--scratch-mib", type=int, default=None, help="Web /tmp emptyDir scratch size override in MiB (128–32768)")
    prev_up.add_argument("--service-binding", action="append", default=None, dest="service_bindings", help="Enrolled HTTP service binding name (repeatable)")
    prev_up.add_argument("--idle-pool", default=None, help="Shared HTTP sleep pool name")
    prev_up.add_argument("--domain", action="append", default=[], help="Delegated preview hostname template (e.g. pr-{pr}.preview.example.com)")
    prev_up.add_argument("--alias", default=None, help="Optional <slug>.pangea.host alias template (default: <preview-name>)")
    prev_up.add_argument("--no-alias", action="store_true", default=None, help="Do not automatically assign a <preview-name>.pangea.host alias")
    prev_up.add_argument("--github-repository-id", type=int, default=None, help="GitHub numeric repository ID for App Group linking")
    prev_up.add_argument("--env", action="append", default=[], metavar="KEY=VALUE", help="Non-secret runtime environment override (supports {base}, {pr})")
    prev_up.add_argument("--secrets-file", type=Path, default=None, help="Private chmod-600 .env file of encrypted runtime secrets")
    prev_up.add_argument("--secret-set", action="append", default=None, dest="secret_sets", help="Workspace secret set name to attach/inherit (repeatable; overrides pangea.yaml)")
    prev_up.add_argument("--image", default=None, help="Deploy an already-published image reference instead of packaging directory")
    prev_up.add_argument("--rebuild", action="store_true", help="Force fresh container build")
    prev_up.add_argument("--ttl-stopped-seconds", type=int, default=None, help="Optional automatic purge TTL after stop (60..31536000)")
    prev_up.add_argument("--allow-lab", action="store_true", help="Acknowledge disposable-lab capability")
    prev_up.add_argument("--wait", type=int, default=None, help="Seconds to wait for deploy completion (default: 300)")
    prev_down = preview_sub.add_parser("down", help="Idempotently stop and permanently purge a PR preview environment")
    prev_down.add_argument("--pr", type=int, required=True, help="Pull request number (1..9999999)")
    prev_down.add_argument("--directory", type=Path, default=Path("."))
    prev_down.add_argument("--name", default=None, help="Explicit preview project name override")
    prev_down.add_argument("--base-name", default=None, help="Base name for {base}-pr-{pr}")
    prev_down.add_argument("--name-template", default=None, help="Project name template (default: '{base}-pr-{pr}')")
    prev_down.add_argument("--clone-from", default=None, help="Base project ID (prj_...) used to derive {base}")
    prev_down.add_argument("--stop-only", action="store_true", help="Stop the preview without permanently deleting it")
    prev_down.add_argument("--retry", action="store_true", help="Explicitly retry a stalled deletion in attention/blocked state or purge an attention-state preview (owner-only)")
    prev_down.add_argument("--wait", type=int, default=None, help="Seconds to wait for stop/deletion confirmation (default: 900)")
    restore = sub.add_parser("restore", help="Restore a verified backup into a new empty HTTP project")
    restore.add_argument("backup_id")
    restore.add_argument("--directory", type=Path, default=Path("."))
    access_cmd = sub.add_parser("access", help="Manage Pangea edge access protection policies and tokens")
    access_sub = access_cmd.add_subparsers(dest="access_action", required=True)
    def _acc_proj(p):
        p.add_argument("--project", default=None, help="Target project ID or name")
        p.add_argument("--directory", type=Path, default=Path("."))
        p.add_argument("--json", action="store_true")
    def _acc_pol(p, *, dmode="protected"):
        p.add_argument("--mode", choices=("protected", "public"), default=dmode)
        p.add_argument("--workspace-members", action=argparse.BooleanOptionalAction, default=True)
        p.add_argument("--allow-email", action="append", default=[], dest="allowed_emails")
        p.add_argument("--allow-domain", action="append", default=[], dest="allowed_domains")
        p.add_argument("--allow-any-pangea-user", action=argparse.BooleanOptionalAction, default=False)
        p.add_argument("--bypass", action="append", default=[], dest="bypass_paths")
    _acc_proj(access_sub.add_parser("show", help="Show effective access protection policy"))
    acc_set = access_sub.add_parser("set", help="Set access protection policy")
    _acc_pol(acc_set)
    acc_set.add_argument("--inherit-preview-default", action=argparse.BooleanOptionalAction, default=None)
    _acc_proj(acc_set)
    _acc_proj(access_sub.add_parser("off", help="Turn off access protection"))
    acc_tok_sub = access_sub.add_parser("token", help="Manage access tokens (pga_acc_...)").add_subparsers(dest="access_token_action", required=True)
    acc_tok_create = acc_tok_sub.add_parser("create", help="Create a project access token")
    acc_tok_create.add_argument("--label", required=True)
    acc_tok_create.add_argument("--expires-seconds", type=int, default=None)
    _acc_proj(acc_tok_create)
    _acc_proj(acc_tok_sub.add_parser("list", help="List project access tokens"))
    acc_tok_rev = acc_tok_sub.add_parser("revoke", help="Revoke a project access token")
    acc_tok_rev.add_argument("token_id", help="Access token ID (acc_...)")
    _acc_proj(acc_tok_rev)
    acc_def_sub = access_sub.add_parser("default", help="Manage repo preview access defaults").add_subparsers(dest="access_default_action", required=True)
    def _acc_def(p, repo_required=True):
        if repo_required:
            p.add_argument("repo_id", type=int)
        p.add_argument("--workspace", default=None)
        p.add_argument("--json", action="store_true")
    acc_def_list = acc_def_sub.add_parser("list", help="List repository preview defaults")
    acc_def_list.add_argument("--repo-id", type=int, default=None)
    _acc_def(acc_def_list, repo_required=False)
    _acc_def(acc_def_sub.add_parser("show", help="Show a repository preview default"))
    acc_def_set = acc_def_sub.add_parser("set", help="Set a repository preview default")
    _acc_pol(acc_def_set)
    _acc_def(acc_def_set)
    _acc_def(acc_def_sub.add_parser("off", help="Turn off a repository preview default"))
    waf_cmd = sub.add_parser("waf", help="Manage Pangea edge WAF policies for an HTTP project")
    waf_sub = waf_cmd.add_subparsers(dest="waf_action", required=True)
    _acc_proj(waf_sub.add_parser("show", help="Show effective project WAF policy"))
    waf_set = waf_sub.add_parser("set", help="Set project WAF policy")
    waf_set.add_argument("--mode", choices=("protect", "monitor", "off"), default="protect")
    waf_set.add_argument("--sensitivity", choices=("baseline", "standard", "strict"), default="baseline")
    waf_set.add_argument("--protect", action="append", default=[], dest="protected_paths")
    waf_set.add_argument("--bypass", action="append", default=[], dest="bypass_paths")
    _acc_proj(waf_set)
    _acc_proj(waf_sub.add_parser("reset", help="Reset project WAF policy to platform defaults"))
    analytics_cmd = sub.add_parser("analytics", help="Manage cookieless web analytics (Umami) for an HTTP project")
    analytics_sub = analytics_cmd.add_subparsers(dest="analytics_action", required=True)
    def _ana_proj(p):
        p.add_argument("--project", default=None, help="Target project ID or name")
        p.add_argument("--directory", type=Path, default=Path("."))
        p.add_argument("--json", action="store_true")
    _ana_proj(analytics_sub.add_parser("show", help="Show project analytics configuration, share URL, and embed snippet"))
    ana_en = analytics_sub.add_parser("enable", help="Enable cookieless web analytics for an HTTP project")
    ana_en.add_argument("--domain", default=None, help="Optional primary hostname override")
    ana_en.add_argument("--rotate-share", action="store_true", help="Rotate the public read-only Umami share link ID")
    _ana_proj(ana_en)
    _ana_proj(analytics_sub.add_parser("disable", help="Disable web analytics and delete the project's Umami site"))
    ana_stats = analytics_sub.add_parser("stats", help="Fetch aggregated web analytics stats for a project")
    ana_stats.add_argument("--range", choices=("24h", "7d", "30d"), default="7d", help="Time range (default: 7d)")
    _ana_proj(ana_stats)
    auth_cmd = sub.add_parser("auth", help="Manage self-service Pangea Sign-In (OIDC app login) for an HTTP project")
    auth_sub = auth_cmd.add_subparsers(dest="auth_action", required=True)
    def _auth_proj(p):
        p.add_argument("--project", default=None, help="Target project ID or name")
        p.add_argument("--directory", type=Path, default=Path("."))
    _auth_proj(auth_sub.add_parser("show", help="Show Pangea Sign-In configuration for a project"))
    auth_enable = auth_sub.add_parser("enable", help="Enable Pangea Sign-In for a published HTTP project")
    _auth_proj(auth_enable)
    auth_enable.add_argument("--providers", choices=("google", "google,github"), default=None, help="Sign-in providers ('google' or 'google,github')")
    auth_sync = auth_sub.add_parser("sync", help="Sync Pangea Sign-In callback origin and providers to the current published URL")
    _auth_proj(auth_sync)
    auth_sync.add_argument("--providers", choices=("google", "google,github"), default=None, help="Sign-in providers ('google' or 'google,github')")
    _auth_proj(auth_sub.add_parser("disable", help="Disable Pangea Sign-In for a project"))
    restore.add_argument("--project", default=None, help="Target project ID (prj_...) or name directly without pangea.yaml")
    restore.add_argument("--request-key")
    operation = sub.add_parser("operation")
    operation.add_argument("id")
    operation.add_argument("--events", action="store_true")
    operation.add_argument("--logs", choices=["build", "migration", "health"])
    operation.add_argument("--offset", type=int, default=0)
    for action in ("whoami", "projects", "usage"):
        sub.add_parser(action)
    sub.add_parser("ci-registration-info", help="Read CI eligibility and GitHub installation instructions")
    register = sub.add_parser("ci-register", help="Register Pod-native repository CI (via flags or --request JSON)")
    register.add_argument("--request", type=Path, default=None, help="Canonical registration JSON file (alternative to --repo)")
    register.add_argument("--repo", default=None, help="GitHub repository <owner>/<name> (alternative to --request)")
    register.add_argument("--name", default=None, help="CI enrollment name slug (defaults to sanitized repo name)")
    register.add_argument("--branch", default=None, help="Target branch (defaults to GitHub repo default branch)")
    register.add_argument("--runtime", choices=_CI_RUNTIME_CHOICES, default="node-22", help="Pod-native runtime preset (default: node-22)")
    register.add_argument("--services", nargs="+", action="extend", choices=_CI_SERVICE_CHOICES, default=[], help="Ephemeral CI service sidecars")
    register.add_argument("--job-name", default="test", help="CI job profile key (default: test)")
    register.add_argument("--cpu-m", type=int, default=4000, help="Job CPU limit in millicores (default: 4000)")
    register.add_argument("--memory-mib", type=int, default=4096, help="Job memory limit in MiB (default: 4096)")
    register.add_argument("--scratch-mib", type=int, default=8192, help="Job /work scratch size in MiB (default: 8192)")
    register.add_argument("--timeout-seconds", type=int, default=1800, help="Job timeout in seconds (default: 1800)")
    register.add_argument("--workflows", choices=("same-repo", "*"), default="same-repo", help="Allowed workflow policy for non-privileged CI (default: same-repo)")
    register.add_argument("--github-token-file", type=Path, default=None, help="Private 0600 file containing temporary GitHub admin token")
    register.add_argument("--use-gh-auth", action="store_true", help="Read temporary GitHub admin token from local `gh auth token`")
    register.add_argument("--link-app", default=None, help="Optional HTTP app project ID or name to link to this repository for Your apps grouping")
    register.add_argument("--directory", type=Path, default=None, help="Optional local directory with pangea.yaml to link to this repository")
    ci_update = sub.add_parser("ci-update", help="Update an existing self-service CI registration in place")
    ci_update.add_argument("project", help="Existing CI project ID (prj_...)")
    ci_update.add_argument("--request", type=Path, default=None, help="Canonical registration JSON file (alternative to flags)")
    ci_update.add_argument("--repo", default=None, help="GitHub repository <owner>/<name> (defaults to existing registration)")
    ci_update.add_argument("--name", default=None, help="CI enrollment name slug (defaults to existing registration)")
    ci_update.add_argument("--branch", default=None, help="Target branch (defaults to GitHub repo default branch)")
    ci_update.add_argument("--runtime", choices=_CI_RUNTIME_CHOICES, default="node-22", help="Pod-native runtime preset (default: node-22)")
    ci_update.add_argument("--services", nargs="+", action="extend", choices=_CI_SERVICE_CHOICES, default=[], help="Ephemeral CI service sidecars")
    ci_update.add_argument("--job-name", default="test", help="CI job profile key (default: test)")
    ci_update.add_argument("--cpu-m", type=int, default=4000, help="Job CPU limit in millicores (default: 4000)")
    ci_update.add_argument("--memory-mib", type=int, default=4096, help="Job memory limit in MiB (default: 4096)")
    ci_update.add_argument("--scratch-mib", type=int, default=8192, help="Job /work scratch size in MiB (default: 8192)")
    ci_update.add_argument("--timeout-seconds", type=int, default=1800, help="Job timeout in seconds (default: 1800)")
    ci_update.add_argument("--workflows", choices=("same-repo", "*"), default="same-repo", help="Allowed workflow policy for non-privileged CI (default: same-repo)")
    ci_update.add_argument("--github-token-file", type=Path, default=None, help="Private 0600 file containing temporary GitHub admin token")
    ci_update.add_argument("--use-gh-auth", action="store_true", help="Read temporary GitHub admin token from local `gh auth token`")
    ci_unregister = sub.add_parser("ci-unregister", help="Unregister and delete a self-service CI project so it can be cleanly re-registered")
    ci_unregister.add_argument("project", help="Existing CI project ID (prj_...)")
    registration = sub.add_parser("ci-registration")
    registration.add_argument("project")
    ci_workflows = sub.add_parser("ci-workflows", help="Read or update allowed CI workflow SHA-256 hashes or same-repo policy")
    ci_workflows.add_argument("project")
    ci_workflows.add_argument("--allow-same-repo", action="store_true", help="Allow any same-repo .github/workflows/*.yml on non-privileged Pod-native CI")
    ci_workflows.add_argument("--sha256", nargs="+", action="extend", default=[], help="Explicit allowed workflow SHA-256 hex digests (1..8)")
    ci_workflows.add_argument("--from-file", nargs="+", action="extend", type=Path, default=[], help="Compute SHA-256 from local .github/workflows/*.yml files")
    ci_workflows.add_argument("--workflow", default=None, help="Target workflow path (.github/workflows/<name>.yml)")
    ci_workflows.add_argument("--job-profile", default=None, help="Target CI job profile when multiple profiles exist")
    ci_oidc_cmd = sub.add_parser("ci-oidc", help="Manage self-service Keyless GitHub Actions OIDC enrollments (PANGEA_OIDC=1)")
    ci_oidc_sub = ci_oidc_cmd.add_subparsers(dest="ci_oidc_action", required=True)
    ci_oidc_list = ci_oidc_sub.add_parser("list", help="List GitHub Actions OIDC repository enrollments")
    ci_oidc_list.add_argument("--workspace", default=None, help="Filter by workspace ID (ws_...)")
    ci_oidc_get = ci_oidc_sub.add_parser("get", help="Get one GitHub Actions OIDC enrollment by repository ID")
    ci_oidc_get.add_argument("repository_id", type=int, help="Numeric GitHub repository ID")
    ci_oidc_set = ci_oidc_sub.add_parser("set", help="Enroll or update a GitHub repository for Keyless GitHub Actions OIDC")
    ci_oidc_set.add_argument("--repo", default=None, help="GitHub repository <owner>/<name> (defaults to origin git remote)")
    ci_oidc_set.add_argument("--repo-id", type=int, default=None, help="Numeric GitHub repository ID (auto-resolved when GitHub token is given)")
    ci_oidc_set.add_argument("--workspace", default=None, help="Target workspace ID (defaults to active workspace)")
    ci_oidc_set.add_argument("--branch", dest="branches", action="append", default=[], help="Allowed push/workflow_dispatch branch name (repeatable)")
    ci_oidc_pr = ci_oidc_set.add_mutually_exclusive_group()
    ci_oidc_pr.add_argument("--allow-pr", dest="allow_pr", action="store_true", default=True, help="Allow pull_request previews via OIDC (default)")
    ci_oidc_pr.add_argument("--no-allow-pr", dest="allow_pr", action="store_false", help="Disallow pull_request OIDC token exchange")
    ci_oidc_set.add_argument("--disabled", action="store_true", help="Disable OIDC token exchange for this enrollment")
    ci_oidc_set.add_argument("--github-token-file", type=Path, default=None, help="Private 0600 file containing temporary GitHub admin token")
    ci_oidc_set.add_argument("--use-gh-auth", action="store_true", help="Read temporary GitHub admin token from local `gh auth token`")
    ci_oidc_set.add_argument("--project", default=None, help="Optional HTTP project ID (prj_...) or name to link to this repository")
    ci_oidc_del = ci_oidc_sub.add_parser("delete", help="Delete a GitHub Actions OIDC enrollment")
    ci_oidc_del.add_argument("repository_id", type=int, help="Numeric GitHub repository ID")
    args = parser.parse_args()
    try:
        if args.action == "doctor":
            from .doctor import check_directory
            report = check_directory(args.directory, dockerfile=args.dockerfile)
            print(json.dumps(report, ensure_ascii=False))
            if not report["ok"]:
                raise SystemExit(1)
            return
        if args.action == "guide":
            from . import agent_guide
            try:
                guide_data = agent_guide.get_guide(args.topic)
            except ValueError as exc:
                if args.json:
                    print(
                        json.dumps(
                            {"error": str(exc), "available_topics": agent_guide.available_topics()},
                            ensure_ascii=False,
                        ),
                        file=sys.stderr,
                    )
                else:
                    print(str(exc), file=sys.stderr)
                raise SystemExit(2) from None
            if args.json:
                print(json.dumps(guide_data, ensure_ascii=False))
            else:
                topics_str = ", ".join(guide_data["available_topics"])
                print(
                    f"# {guide_data['title']}\n\n"
                    f"Docs: {guide_data['docs_url']}\n"
                    f"Topics: {topics_str}\n\n"
                    f"{guide_data['content']}"
                )
            return
        if args.action == "login":
            if args.start and args.finish:
                raise ValueError("Cannot combine --start and --finish")
            if args.token_file is not None and (args.start or args.finish):
                raise ValueError("Cannot combine --token-file with --start or --finish")
            chosen_endpoint = args.endpoint or os.environ.get("PANGEA_ENDPOINT", "https://pangea.host/api/agent").strip()
            if args.token_file is None:
                mode = "start" if args.start else ("finish" if args.finish else "interactive")
                _device_login(
                    chosen_endpoint,
                    label=args.label,
                    read_only=bool(args.read_only),
                    no_browser=bool(args.no_browser),
                    profile_name=args.profile,
                    mode=mode,
                    wait_seconds=args.wait,
                    force=bool(args.force),
                )
                return
            if (args.token_file.is_symlink() or not args.token_file.is_file()
                    or args.token_file.stat().st_mode & 0o077 or args.token_file.stat().st_size > 1024):
                raise ValueError("Token file must be a regular private file (chmod 600); do not import a shared download")
            profile = {"endpoint": endpoint(chosen_endpoint), "token": args.token_file.read_text().strip()}
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,512}", profile["token"]):
                raise ValueError("Invalid token file")
            me = Client(profile).call("/v1/me")
            _write_private_profile(profile_path(args.profile), profile)
            print(json.dumps(me))
            return
        path = profile_path(args.profile)
        explicit_profile = bool(
            args.profile is not None
            or os.environ.get("PANGEA_PROFILE", "").strip()
        )
        raw_env_token = os.environ.get("PANGEA_TOKEN", "").strip() if not explicit_profile else ""
        explicit_env_token = raw_env_token if (raw_env_token and not raw_env_token.startswith("pga_ci_")) else ""
        ambient_ci_token = raw_env_token if raw_env_token.startswith("pga_ci_") else ""
        ci_token_file = os.environ.get("PANGEA_CI_TOKEN_FILE", "").strip() if not explicit_profile else ""
        use_oidc = _parse_oidc_bool(os.environ.get("PANGEA_OIDC", "")) if not explicit_profile else False
        if explicit_env_token:
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,512}", explicit_env_token):
                raise ValueError("Invalid PANGEA_TOKEN format")
            env_ep = os.environ.get("PANGEA_ENDPOINT", "https://pangea.host/api/agent").strip()
            client = Client({"endpoint": endpoint(env_ep), "token": explicit_env_token})
        elif explicit_profile:
            client = _load_client_profile(path)
        elif ambient_ci_token:
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,512}", ambient_ci_token):
                raise ValueError("Invalid CI runner token format")
            ci_ep = (
                os.environ.get("PANGEA_ENDPOINT", "").strip()
                or os.environ.get("PANGEA_CI_ENDPOINT", "").strip()
                or "https://pangea.host/api/agent"
            )
            client = Client({"endpoint": endpoint(ci_ep), "token": ambient_ci_token})
        elif ci_token_file:
            tf = Path(ci_token_file)
            if tf.is_symlink() or not tf.is_file() or tf.stat().st_size > 1024:
                raise ValueError("Invalid PANGEA_CI_TOKEN_FILE")
            ci_tok = tf.read_text().strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,512}", ci_tok):
                raise ValueError("Invalid CI runner token format")
            ci_ep = (
                os.environ.get("PANGEA_ENDPOINT", "").strip()
                or os.environ.get("PANGEA_CI_ENDPOINT", "").strip()
                or "https://pangea.host/api/agent"
            )
            client = Client({"endpoint": endpoint(ci_ep), "token": ci_tok})
        elif use_oidc:
            oidc_ep = (
                os.environ.get("PANGEA_ENDPOINT", "").strip()
                or os.environ.get("PANGEA_CI_ENDPOINT", "").strip()
                or "https://pangea.host/api/agent"
            )
            ci_tok = exchange_github_oidc_token(oidc_ep)
            client = Client({"endpoint": endpoint(oidc_ep), "token": ci_tok})
        else:
            client = _load_client_profile(path)
        if args.action == "mcp":
            from .mcp_server import serve_stdio
            serve_stdio(client)
            return
        if args.action == "export":
            if args.project_pos and args.project and args.project_pos != args.project:
                raise ValueError("Conflicting positional project and --project arguments")
            proj_target = args.project or args.project_pos
            if args.wait < 1 or args.wait > 900:
                raise ValueError("--wait must be between 1 and 900 seconds")
            out = run_export_download(
                client,
                project_arg=proj_target,
                directory=None if proj_target else args.directory,
                output_path=args.output,
                request_key=args.request_key,
                wait_seconds=args.wait,
            )
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(
                    f"Exported /data snapshot for {out['name']} ({out['project']}) -> {out['output_path']} "
                    f"({out['bytes']} bytes, sha256:{out['sha256']})"
                )
            return
        if args.action == "analytics":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.analytics_action == "show":
                res = client.call(f"/v1/projects/{pid}/analytics")
            elif args.analytics_action == "enable":
                body = {"rotate_share": bool(args.rotate_share)}
                if args.domain is not None:
                    body["domain"] = args.domain
                res = client.call(f"/v1/projects/{pid}/analytics", "PUT", body)
            elif args.analytics_action == "disable":
                res = client.call(f"/v1/projects/{pid}/analytics", "DELETE")
            elif args.analytics_action == "stats":
                res = client.call(f"/v1/projects/{pid}/analytics/stats?range={urllib.parse.quote(args.range)}")
            else:
                raise ValueError("Unknown analytics action")
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "auth":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.auth_action == "show":
                res = client.call(f"/v1/projects/{pid}/app-login")
            elif args.auth_action in ("enable", "sync"):
                body = {}
                if args.providers is not None:
                    body["providers"] = args.providers.split(",")
                res = client.call(
                    f"/v1/projects/{pid}/app-login",
                    "POST" if args.auth_action == "enable" else "PUT",
                    body,
                )
            elif args.auth_action == "disable":
                res = client.call(f"/v1/projects/{pid}/app-login", "DELETE")
            else:
                raise ValueError("Unknown auth action")
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "access":
            if args.access_action == "default":
                ws_q = f"?workspace={urllib.parse.quote(args.workspace)}" if args.workspace else ""
                if args.access_default_action == "list":
                    qs = []
                    if args.workspace:
                        qs.append(f"workspace={urllib.parse.quote(args.workspace)}")
                    if args.repo_id is not None:
                        qs.append(f"github_repository_id={args.repo_id}")
                    suffix = ("?" + "&".join(qs)) if qs else ""
                    res = client.call("/v1/access/preview-defaults" + suffix)
                elif args.access_default_action == "show":
                    res = client.call(f"/v1/access/preview-defaults/{args.repo_id}{ws_q}")
                elif args.access_default_action == "set":
                    body = {
                        "mode": args.mode,
                        "allow_workspace_members": bool(args.workspace_members),
                        "allowed_emails": list(args.allowed_emails),
                        "allowed_domains": list(args.allowed_domains),
                        "allow_any_pangea_user": bool(args.allow_any_pangea_user),
                        "bypass_paths": list(args.bypass_paths),
                    }
                    if args.workspace:
                        body["workspace"] = args.workspace
                    res = client.call(f"/v1/access/preview-defaults/{args.repo_id}", "PUT", body)
                elif args.access_default_action == "off":
                    res = client.call(f"/v1/access/preview-defaults/{args.repo_id}{ws_q}", "DELETE")
                else:
                    raise ValueError("Unknown access default action")
                print(json.dumps(res, ensure_ascii=False))
                return
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.access_action == "show":
                res = client.call(f"/v1/projects/{pid}/access")
            elif args.access_action == "set":
                body = {
                    "mode": args.mode,
                    "allow_workspace_members": bool(args.workspace_members),
                    "allowed_emails": list(args.allowed_emails),
                    "allowed_domains": list(args.allowed_domains),
                    "allow_any_pangea_user": bool(args.allow_any_pangea_user),
                    "bypass_paths": list(args.bypass_paths),
                }
                if args.inherit_preview_default is not None:
                    body["inherit_preview_default"] = bool(args.inherit_preview_default)
                res = client.call(f"/v1/projects/{pid}/access", "PUT", body)
            elif args.access_action == "off":
                res = client.call(f"/v1/projects/{pid}/access", "DELETE")
            elif args.access_action == "token":
                if args.access_token_action == "create":
                    body = {"label": args.label}
                    if args.expires_seconds is not None:
                        body["expires_in_seconds"] = args.expires_seconds
                    res = client.call(f"/v1/projects/{pid}/access/tokens", "POST", body)
                elif args.access_token_action == "list":
                    res = client.call(f"/v1/projects/{pid}/access/tokens")
                elif args.access_token_action == "revoke":
                    res = client.call(f"/v1/projects/{pid}/access/tokens/{args.token_id}", "DELETE")
                else:
                    raise ValueError("Unknown access token action")
            else:
                raise ValueError("Unknown access action")
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "waf":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.waf_action == "show":
                res = client.call(f"/v1/projects/{pid}/waf")
            elif args.waf_action == "set":
                res = client.call(
                    f"/v1/projects/{pid}/waf",
                    "PUT",
                    {
                        "mode": args.mode,
                        "sensitivity": args.sensitivity,
                        "protected_paths": list(args.protected_paths),
                        "bypass_paths": list(args.bypass_paths),
                    },
                )
            elif args.waf_action == "reset":
                res = client.call(f"/v1/projects/{pid}/waf", "DELETE")
            else:
                raise ValueError("Unknown waf action")
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "alias":
            if getattr(args, "project_pos", None) and args.project and args.project_pos != args.project:
                raise ValueError("Conflicting positional project and --project arguments")
            proj_target = args.project or getattr(args, "project_pos", None)
            pid, _ = resolve_target_project(client, proj_target, None if proj_target else args.directory)
            if args.alias_action == "get":
                res = client.call(f"/v1/projects/{pid}/alias")
                if args.json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    alias_obj = res.get("alias") if isinstance(res, dict) else None
                    if isinstance(alias_obj, dict) and alias_obj.get("url"):
                        print(f"Alias: {alias_obj['url']} (phase: {alias_obj.get('phase', 'unknown')}, canonical: {res.get('canonical_url', '')})")
                    else:
                        print(f"No custom alias configured for {pid} (canonical: {res.get('canonical_url', '') if isinstance(res, dict) else ''})")
                return
            req_key = getattr(args, "request_key", None) or uuid.uuid4().hex
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", req_key):
                raise ValueError("Request key must contain 16–100 letters, digits, underscores or hyphens")
            if args.alias_action == "set":
                slug = validate_alias_slug(args.slug)
                res = client.call(f"/v1/projects/{pid}/alias?wait=true", "PUT", {"slug": slug}, req_key)
                if args.json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    alias_obj = res.get("alias") if isinstance(res, dict) else None
                    url_str = alias_obj.get("url") if isinstance(alias_obj, dict) else f"https://{slug}.pangea.host"
                    print(f"Configured alias for {pid}: {url_str}")
                return
            if args.alias_action == "delete":
                res = client.call(f"/v1/projects/{pid}/alias?wait=true", "DELETE", None, req_key)
                if args.json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    print(f"Removed custom alias for {pid}")
                return
            raise ValueError("Unknown alias action")
        if args.action == "domains":
            if getattr(args, "project_pos", None) and args.project and args.project_pos != args.project:
                raise ValueError("Conflicting positional project and --project arguments")
            proj_target = args.project or getattr(args, "project_pos", None)
            pid, _ = resolve_target_project(client, proj_target, None if proj_target else args.directory)
            if args.domains_action == "list":
                res = client.call(f"/v1/projects/{pid}/domains")
                if args.json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    items = res.get("domains") if isinstance(res, dict) else []
                    if not items:
                        print(f"No custom domains configured for {pid} (CNAME target: {res.get('cname_target', '') if isinstance(res, dict) else ''})")
                    else:
                        for d in items:
                            print(f"{d['hostname']} [{d.get('phase', d.get('status'))}] TXT {d['txt_name']}={d['txt_value']} -> CNAME {d['cname_target']}")
                return
            req_key = getattr(args, "request_key", None) or uuid.uuid4().hex
            if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", req_key):
                raise ValueError("Request key must contain 16–100 letters, digits, underscores or hyphens")
            host = validate_custom_domain(args.hostname)
            if args.domains_action == "add":
                res = client.call(f"/v1/projects/{pid}/domains", "POST", {"hostname": host}, req_key)
            elif args.domains_action == "verify":
                res = client.call(f"/v1/projects/{pid}/domains/{host}/verify?wait=true", "POST", None, req_key)
            elif args.domains_action == "remove":
                res = client.call(f"/v1/projects/{pid}/domains/{host}?wait=true", "DELETE", None, req_key)
            else:
                raise ValueError("Unknown domains action")
            if args.json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(f"Updated custom domains for {pid}: {len(res.get('domains', []))} configured")
            return
        if args.action == "delete":
            from .previews import delete_project
            if args.wait < 0 or args.wait > 3600:
                raise ValueError("--wait must be between 0 and 3600 seconds")
            print(json.dumps(delete_project(
                client,
                project_id=args.project,
                directory=args.directory,
                stop_first=not args.no_stop,
                confirm_data_loss=args.confirm_data_loss,
                retry=args.retry,
                wait_seconds=args.wait,
            ), ensure_ascii=False))
            return
        if args.action == "rename":
            if not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", args.new_name):
                raise ValueError("Invalid project name; expected 2-40 lowercase letters, digits, or hyphens starting with a letter")
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            res = client.call(f"/v1/projects/{pid}", "PATCH", {"name": args.new_name})
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "repository":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.repository_action == "set":
                if not (0 < args.repository_id < 2**53):
                    raise ValueError("Repository ID must be a positive integer (< 2^53)")
                res = client.call(f"/v1/projects/{pid}", "PATCH", {"github_repository_id": args.repository_id})
            elif args.repository_action == "clear":
                res = client.call(f"/v1/projects/{pid}", "PATCH", {"github_repository_id": None})
            else:
                raise ValueError("Unknown repository action")
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "resources":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.resources_action == "get":
                res = client.call(f"/v1/projects/{pid}/resources")
                print(json.dumps(res, ensure_ascii=False))
                return
            if args.resources_action != "set":
                raise ValueError("Unknown resources action")
            if args.wait < 0 or args.wait > 600:
                raise ValueError("--wait must be between 0 and 600 seconds")
            body = {}
            if args.cpu_m is not None:
                if not (50 <= args.cpu_m <= 32000):
                    raise ValueError("--cpu-m must be between 50 and 32000")
                body["cpu_m"] = args.cpu_m
            if args.memory_mib is not None:
                if not (64 <= args.memory_mib <= 65536):
                    raise ValueError("--memory-mib must be between 64 and 65536")
                body["memory_mib"] = args.memory_mib
            if args.scratch_mib is not None:
                if not (128 <= args.scratch_mib <= 32768):
                    raise ValueError("--scratch-mib must be between 128 and 32768")
                body["scratch_mib"] = args.scratch_mib
            if args.runtime_class is not None:
                body["runtime_class"] = args.runtime_class
            if not body:
                raise ValueError("Specify at least one of --cpu-m, --memory-mib, --scratch-mib, or --runtime-class")
            wait_enabled = not args.no_wait and args.wait > 0
            query = "?wait=true" if wait_enabled else "?wait=false"
            res = client.call(f"/v1/projects/{pid}/resources{query}", "PUT", body)
            deadline = time.monotonic() + (args.wait if wait_enabled else 0)
            while (
                wait_enabled
                and isinstance(res.get("sync"), dict)
                and res["sync"].get("status") in ("pending", "running")
                and time.monotonic() < deadline
            ):
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                res = client.call(f"/v1/projects/{pid}/resources")
            print(json.dumps(res, ensure_ascii=False))
            if isinstance(res.get("sync"), dict) and res["sync"].get("status") == "failed":
                raise SystemExit(2)
            yaml_path = (args.directory or Path(".")) / "pangea.yaml"
            if args.project is None and not yaml_path.is_symlink() and yaml_path.is_file():
                from .generic_http import DEFAULT_RUNTIME_CLASS, DEFAULT_WEB_SCRATCH_MIB
                local_cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
                if (
                    isinstance(local_cfg, dict)
                    and local_cfg.get("project") == pid
                    and local_cfg.get("template") == HTTP
                    and isinstance(local_cfg.get("http"), dict)
                ):
                    updated_http = dict(local_cfg["http"])
                    if isinstance(res.get("resources"), dict):
                        updated_http["resources"] = {
                            "cpu_m": res["resources"]["cpu_m"],
                            "memory_mib": res["resources"]["memory_mib"],
                        }
                    if isinstance(res.get("scratch_mib"), int):
                        if res["scratch_mib"] == DEFAULT_WEB_SCRATCH_MIB:
                            updated_http.pop("scratch_mib", None)
                        else:
                            updated_http["scratch_mib"] = res["scratch_mib"]
                    if res.get("runtime_class") in ("gvisor", "runc"):
                        if res["runtime_class"] == DEFAULT_RUNTIME_CLASS:
                            updated_http.pop("runtime_class", None)
                        else:
                            updated_http["runtime_class"] = res["runtime_class"]
                    local_cfg["http"] = http_config(updated_http)
                    yaml_path.write_text(yaml.safe_dump(local_cfg, sort_keys=False), encoding="utf-8")
            return
        if args.action == "autoscaling":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.autoscaling_action == "get":
                res = client.call(f"/v1/projects/{pid}/autoscaling")
                print(json.dumps(res, ensure_ascii=False))
                return
            if args.wait < 0 or args.wait > 600:
                raise ValueError("--wait must be between 0 and 600 seconds")
            wait_enabled = not args.no_wait and args.wait > 0
            query = "?wait=true" if wait_enabled else "?wait=false"
            if args.autoscaling_action == "set":
                if not 1 <= args.min_replicas <= args.max_replicas <= 64:
                    raise ValueError("--min and --max must satisfy 1 <= min <= max <= 64")
                if not 20 <= args.target_cpu_percent <= 90:
                    raise ValueError("--target-cpu must be between 20 and 90")
                res = client.call(
                    f"/v1/projects/{pid}/autoscaling{query}",
                    "PUT",
                    {
                        "min_replicas": args.min_replicas,
                        "max_replicas": args.max_replicas,
                        "target_cpu_percent": args.target_cpu_percent,
                    },
                )
            elif args.autoscaling_action == "delete":
                res = client.call(f"/v1/projects/{pid}/autoscaling{query}", "DELETE")
            else:
                raise ValueError("Unknown autoscaling action")
            deadline = time.monotonic() + (args.wait if wait_enabled else 0)
            while (
                wait_enabled
                and isinstance(res.get("sync"), dict)
                and res["sync"].get("status") in ("pending", "running")
                and time.monotonic() < deadline
            ):
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                res = client.call(f"/v1/projects/{pid}/autoscaling")
            print(json.dumps(res, ensure_ascii=False))
            if isinstance(res.get("sync"), dict) and res["sync"].get("status") == "failed":
                raise SystemExit(2)
            return
        if args.action == "postgres":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.postgres_action == "get":
                res = client.call(f"/v1/projects/{pid}/postgres")
                print(json.dumps(res, ensure_ascii=False))
                return
            if args.wait < 0 or args.wait > 600:
                raise ValueError("--wait must be between 0 and 600 seconds")
            wait_enabled = not args.no_wait and args.wait > 0
            apply_str = "true" if args.apply_rollout else "false"
            wait_str = "true" if wait_enabled else "false"
            if args.postgres_action == "enable":
                body = {}
                if args.cpu_m is not None:
                    if not 250 <= args.cpu_m <= 8000:
                        raise ValueError("--cpu-m must be between 250 and 8000")
                    body["cpu_m"] = args.cpu_m
                if args.memory_mib is not None:
                    if not 256 <= args.memory_mib <= 16384:
                        raise ValueError("--memory-mib must be between 256 and 16384")
                    body["memory_mib"] = args.memory_mib
                if args.storage_gib is not None:
                    if not 1 <= args.storage_gib <= 256:
                        raise ValueError("--storage-gib must be between 1 and 256")
                    body["storage_gib"] = args.storage_gib
                if args.storage_class is not None:
                    body["storage_class"] = args.storage_class
                if args.no_inject_database_url:
                    body["inject_database_url"] = False
                res = client.call(f"/v1/projects/{pid}/postgres?apply={apply_str}&wait={wait_str}", "PUT", body)
            elif args.postgres_action == "disable":
                if not args.confirm_data_loss:
                    raise ValueError("--confirm-data-loss is required")
                res = client.call(
                    f"/v1/projects/{pid}/postgres?confirm_data_loss=true&apply={apply_str}&wait={wait_str}",
                    "DELETE",
                    {"confirm_data_loss": True, "apply": bool(args.apply_rollout)},
                )
            else:
                raise ValueError("Unknown postgres action")
            deadline = time.monotonic() + (args.wait if wait_enabled else 0)
            while (
                wait_enabled
                and isinstance(res.get("sync"), dict)
                and res["sync"].get("status") in ("pending", "running")
                and time.monotonic() < deadline
            ):
                time.sleep(min(1.5, max(0.0, deadline - time.monotonic())))
                res = client.call(f"/v1/projects/{pid}/postgres")
            print(json.dumps(res, ensure_ascii=False))
            if isinstance(res.get("sync"), dict) and res["sync"].get("status") == "failed":
                raise SystemExit(2)
            return
        if args.action == "redis":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.redis_action in ("get", "status"):
                res = client.call(f"/v1/projects/{pid}/redis")
                print(json.dumps(res, ensure_ascii=False))
                return
            wait_secs = args.wait_timeout if getattr(args, "wait_timeout", None) is not None else args.wait
            if wait_secs < 0 or wait_secs > 600:
                raise ValueError("--wait must be between 0 and 600 seconds")
            wait_enabled = not args.no_wait and wait_secs > 0
            apply_str = "true" if args.apply_rollout else "false"
            wait_str = "true" if wait_enabled else "false"
            if args.redis_action in ("enable", "update"):
                body = {}
                if args.cpu_m is not None:
                    if not 250 <= args.cpu_m <= 4000:
                        raise ValueError("--cpu-m must be between 250 and 4000")
                    body["cpu_m"] = args.cpu_m
                if args.memory_mib is not None:
                    if not 256 <= args.memory_mib <= 8192:
                        raise ValueError("--memory-mib must be between 256 and 8192")
                    body["memory_mib"] = args.memory_mib
                if args.maxmemory_mib is not None:
                    if args.maxmemory_mib < 64:
                        raise ValueError("--maxmemory-mib must be >= 64")
                    body["maxmemory_mib"] = args.maxmemory_mib
                if args.storage_gib is not None:
                    if not 1 <= args.storage_gib <= 256:
                        raise ValueError("--storage-gib must be between 1 and 256")
                    body["storage_gib"] = args.storage_gib
                if args.storage_class is not None:
                    body["storage_class"] = args.storage_class
                if args.maxmemory_policy is not None:
                    body["maxmemory_policy"] = args.maxmemory_policy
                if args.no_inject_redis_url:
                    body["inject_redis_url"] = False
                res = client.call(f"/v1/projects/{pid}/redis?apply={apply_str}&wait={wait_str}", "PUT", body)
            elif args.redis_action == "disable":
                if not args.confirm_data_loss:
                    raise ValueError("--confirm-data-loss is required")
                res = client.call(
                    f"/v1/projects/{pid}/redis?confirm_data_loss=true&apply={apply_str}&wait={wait_str}",
                    "DELETE",
                    {"confirm_data_loss": True, "apply": bool(args.apply_rollout)},
                )
            else:
                raise ValueError("Unknown redis action")
            deadline = time.monotonic() + (wait_secs if wait_enabled else 0)
            while (
                wait_enabled
                and isinstance(res.get("sync"), dict)
                and res["sync"].get("status") in ("pending", "running")
                and time.monotonic() < deadline
            ):
                time.sleep(min(1.5, max(0.0, deadline - time.monotonic())))
                res = client.call(f"/v1/projects/{pid}/redis")
            print(json.dumps(res, ensure_ascii=False))
            if isinstance(res.get("sync"), dict) and res["sync"].get("status") == "failed":
                raise SystemExit(2)
            return
        if args.action == "sleep":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.sleep_action in ("get", "status"):
                res = client.call(f"/v1/projects/{pid}/idle-sleep")
                print(json.dumps(res, ensure_ascii=False))
                return
            if args.wait < 0 or args.wait > 300:
                raise ValueError("--wait must be between 0 and 300 seconds")
            wait_enabled = not args.no_wait and args.wait > 0
            desired_enabled = args.sleep_action == "enable"
            query = "?wait=true" if wait_enabled else "?wait=false"
            res = client.call(f"/v1/projects/{pid}/idle-sleep{query}", "PUT", {"enabled": desired_enabled})
            deadline = time.monotonic() + (args.wait if wait_enabled else 0)
            while (
                wait_enabled
                and isinstance(res.get("sync"), dict)
                and res["sync"].get("status") in ("pending", "running")
                and time.monotonic() < deadline
            ):
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                res = client.call(f"/v1/projects/{pid}/idle-sleep")
            print(json.dumps(res, ensure_ascii=False))
            if isinstance(res.get("sync"), dict) and res["sync"].get("status") == "failed":
                raise SystemExit(2)
            return
        if args.action == "processes":
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.processes_action == "get":
                res = client.call(f"/v1/projects/{pid}/processes")
                print(json.dumps(res, ensure_ascii=False))
                return
            if args.wait < 0 or args.wait > 600:
                raise ValueError("--wait must be between 0 and 600 seconds")
            wait_enabled = not args.no_wait and args.wait > 0
            if args.processes_action == "set":
                raw_bytes = args.file.read_bytes()
                if len(raw_bytes) > 65536:
                    raise ValueError("--file exceeds 65536-byte limit")
                parsed = json.loads(raw_bytes.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("--file must contain a JSON object")
                if set(parsed) == {"processes"} and isinstance(parsed["processes"], dict) and "args" not in parsed["processes"]:
                    processes_map = parsed["processes"]
                else:
                    processes_map = parsed
                query = "?wait=true" if wait_enabled else "?wait=false"
                res = client.call(f"/v1/projects/{pid}/processes{query}", "PUT", {"processes": processes_map})
            elif args.processes_action == "delete":
                if bool(args.name) == bool(args.all):
                    raise ValueError("Pass either --name <process> or --all")
                params = {"wait": "true" if wait_enabled else "false"}
                if args.name:
                    if not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", args.name) or args.name in ("web", "redis", "db", "access", "builder"):
                        raise ValueError(f"Invalid process name: {args.name}")
                    params["name"] = args.name
                query = "?" + urllib.parse.urlencode(params)
                res = client.call(f"/v1/projects/{pid}/processes{query}", "DELETE")
            else:
                raise ValueError("Unknown processes action")
            deadline = time.monotonic() + (args.wait if wait_enabled else 0)
            while (
                wait_enabled
                and isinstance(res.get("sync"), dict)
                and res["sync"].get("status") in ("pending", "running")
                and time.monotonic() < deadline
            ):
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
                res = client.call(f"/v1/projects/{pid}/processes")
            print(json.dumps(res, ensure_ascii=False))
            if isinstance(res.get("sync"), dict) and res["sync"].get("status") == "failed":
                raise SystemExit(2)
            return
        if args.action == "sessions":
            pid = _resolve_session_target(client, args.project, args.directory)
            if args.sessions_action == "pool":
                if args.sessions_pool_action == "get":
                    res = client.call(f"/v1/projects/{pid}/session-pool")
                elif args.sessions_pool_action == "set":
                    wait_q = "?wait=false" if args.no_wait else "?wait=true"
                    body = {
                        "enabled": bool(args.enabled),
                        "warm_replicas": args.warm_replicas,
                        "max_concurrent": args.max_concurrent,
                        "cpu_m": args.cpu_m,
                        "memory_mib": args.memory_mib,
                        "scratch_mib": args.scratch_mib,
                        "default_idle_ttl_seconds": args.idle_ttl,
                        "max_ttl_seconds": args.max_ttl,
                        "inherit_secrets": bool(args.inherit_secrets),
                        "allowed_secret_keys": list(args.allowed_secret_keys or []),
                        "exec_mode": args.exec_mode,
                    }
                    egress_proxies = _parse_egress_proxy_specs(args.egress_proxies_json, args.egress_proxy)
                    if egress_proxies is not None:
                        body["egress_proxies"] = egress_proxies
                    res = client.call(f"/v1/projects/{pid}/session-pool{wait_q}", "PUT", body)
                elif args.sessions_pool_action == "delete":
                    wait_q = "?wait=false" if args.no_wait else "?wait=true"
                    res = client.call(f"/v1/projects/{pid}/session-pool{wait_q}", "DELETE")
                else:
                    raise ValueError("Unknown sessions pool action")
            elif args.sessions_action == "create":
                if (args.cpu_m is None) != (args.memory_mib is None):
                    raise ValueError("Provide both --cpu-m and --memory-mib when overriding session resources")
                body: dict = {}
                if args.env:
                    body["env"] = _parse_env_pairs(args.env)
                if args.file:
                    body["files"] = _parse_session_file_pairs(args.file)
                if args.idle_ttl is not None:
                    body["idle_ttl_seconds"] = args.idle_ttl
                if args.max_ttl is not None:
                    body["max_ttl_seconds"] = args.max_ttl
                if args.cpu_m is not None:
                    body["resources"] = {"cpu_m": args.cpu_m, "memory_mib": args.memory_mib}
                wait_q = "?wait=false" if args.no_wait else "?wait=true"
                res = client.call(f"/v1/projects/{pid}/sessions{wait_q}", "POST", body, args.idempotency_key)
            elif args.sessions_action == "list":
                q = "?include_inactive=true" if args.all else ""
                res = client.call(f"/v1/projects/{pid}/sessions{q}")
            elif args.sessions_action == "get":
                if not re.fullmatch(r"ses_[0-9a-f]{12,32}", args.session_id):
                    raise ValueError("Invalid session_id; expected ses_<hex>")
                res = client.call(f"/v1/projects/{pid}/sessions/{args.session_id}")
            elif args.sessions_action == "touch":
                if not re.fullmatch(r"ses_[0-9a-f]{12,32}", args.session_id):
                    raise ValueError("Invalid session_id; expected ses_<hex>")
                body = {"extend_seconds": args.extend_seconds} if args.extend_seconds is not None else {}
                res = client.call(f"/v1/projects/{pid}/sessions/{args.session_id}/touch", "POST", body)
            elif args.sessions_action == "pause":
                if not re.fullmatch(r"ses_[0-9a-f]{12,32}", args.session_id):
                    raise ValueError("Invalid session_id; expected ses_<hex>")
                body: dict = {}
                if args.paths is not None:
                    body["paths"] = list(args.paths)
                if args.ttl_days is not None:
                    body["ttl_days"] = args.ttl_days
                wait_q = "?wait=false" if args.no_wait else "?wait=true"
                res = client.call(f"/v1/projects/{pid}/sessions/{args.session_id}/pause{wait_q}", "POST", body)
            elif args.sessions_action == "resume":
                if not re.fullmatch(r"ses_[0-9a-f]{12,32}", args.session_id):
                    raise ValueError("Invalid session_id; expected ses_<hex>")
                body = {}
                if args.idle_ttl is not None:
                    body["idle_ttl_seconds"] = args.idle_ttl
                if args.max_ttl is not None:
                    body["max_ttl_seconds"] = args.max_ttl
                wait_q = "?wait=false" if args.no_wait else "?wait=true"
                res = client.call(f"/v1/projects/{pid}/sessions/{args.session_id}/resume{wait_q}", "POST", body)
            elif args.sessions_action == "delete":
                if not re.fullmatch(r"ses_[0-9a-f]{12,32}", args.session_id):
                    raise ValueError("Invalid session_id; expected ses_<hex>")
                wait_q = "?wait=false" if args.no_wait else "?wait=true"
                res = client.call(f"/v1/projects/{pid}/sessions/{args.session_id}{wait_q}", "DELETE")
            elif args.sessions_action == "token":
                if args.sessions_token_action == "create":
                    res = client.call(
                        f"/v1/projects/{pid}/session-tokens",
                        "POST",
                        {"label": args.label, "ttl_days": args.ttl_days},
                    )
                elif args.sessions_token_action == "list":
                    res = client.call(f"/v1/projects/{pid}/session-tokens")
                elif args.sessions_token_action == "revoke":
                    if not re.fullmatch(r"stok_[0-9a-f]{32}", args.token_id):
                        raise ValueError("Invalid token_id; expected stok_<32hex>")
                    res = client.call(f"/v1/projects/{pid}/session-tokens/{args.token_id}", "DELETE")
                else:
                    raise ValueError("Unknown sessions token action")
            else:
                raise ValueError("Unknown sessions action")
            print(json.dumps(res, ensure_ascii=False))
            return
        if args.action == "preview":
            from .previews import preview_down, preview_up
            if args.wait is not None and (args.wait < 0 or args.wait > 3600):
                raise ValueError("--wait must be between 0 and 3600 seconds")
            if args.preview_action == "up":
                secrets_map = _load_private_dotenv(args.secrets_file) if args.secrets_file is not None else None
                env_overrides = _parse_env_pairs(args.env) if args.env else None
                out = preview_up(
                    client,
                    pr=args.pr,
                    directory=args.directory,
                    name=args.name,
                    base_name=args.base_name,
                    name_template=args.name_template,
                    clone_from=args.clone_from,
                    dockerfile=args.dockerfile,
                    http_port=args.http_port,
                    health_path=args.health_path,
                    rollout=args.rollout,
                    cpu_m=args.cpu_m,
                    memory_mib=args.memory_mib,
                    scratch_mib=args.scratch_mib,
                    service_bindings=args.service_bindings,
                    idle_pool=args.idle_pool,
                    domain_templates=args.domain,
                    alias=args.alias,
                    disable_alias=args.no_alias,
                    github_repository_id=args.github_repository_id,
                    env_overrides=env_overrides,
                    secrets=secrets_map,
                    secret_sets=args.secret_sets,
                    image=args.image,
                    rebuild=args.rebuild,
                    ttl_stopped_seconds=args.ttl_stopped_seconds,
                    allow_lab=args.allow_lab,
                    wait_seconds=args.wait,
                    stream_logs=True,
                )
                print(json.dumps(out, ensure_ascii=False))
                if out.get("status") in ("failed", "interrupted"):
                    raise SystemExit(2)
                return
            out = preview_down(
                client,
                pr=args.pr,
                directory=args.directory,
                name=args.name,
                base_name=args.base_name,
                name_template=args.name_template,
                clone_from=args.clone_from,
                stop_only=args.stop_only,
                retry=args.retry,
                wait_seconds=args.wait,
                stream_logs=True,
            )
            print(json.dumps(out, ensure_ascii=False))
            return
        if args.action == "ci-registration-info":
            print(json.dumps(client.call("/v1/ci/registration"))); return
        if args.action == "ci-registration":
            if not re.fullmatch(r"prj_[a-f0-9]{32}", args.project): raise ValueError("Invalid project ID")
            print(json.dumps(client.call("/v1/ci/registrations/"+args.project))); return
        if args.action == "ci-workflows":
            try:
                from pangea_execution.workflow_cli import run_ci_workflows
            except ModuleNotFoundError as exc:
                if exc.name and exc.name.split(".")[0] != "pangea_execution":
                    raise
                raise RuntimeError("Execution package (`pangea_execution`) is required for CI workflow actions") from None
            print(json.dumps(run_ci_workflows(
                client, args.project,
                allow_same_repo=args.allow_same_repo,
                sha256_list=args.sha256,
                from_files=args.from_file,
                workflow=args.workflow,
                job_profile=args.job_profile,
            ))); return
        if args.action == "ci-register":
            if bool(args.request) == bool(args.repo):
                raise ValueError("Specify either --request <path> or --repo <owner>/<name>")
            if args.link_app and args.directory is not None:
                raise ValueError("Specify either --link-app or --directory, not both")
            token = _read_private_github_token(args)
            if args.request is not None:
                if args.request.is_symlink() or not args.request.is_file() or args.request.stat().st_size > 14000:
                    raise ValueError("Bounded registration JSON file required")
                request = json.loads(args.request.read_text(encoding="utf-8"))
            else:
                request = _build_ci_register_request(args, token)
            reg_res = client.call("/v1/ci/registrations", "POST", {"request": request, "github_token": token})
            repo_id = request.get("repository_id")
            if (args.link_app or args.directory is not None) and type(repo_id) is int and 0 < repo_id < 2**53:
                app_pid, _ = resolve_target_project(client, args.link_app, None if args.link_app else args.directory)
                linked = client.call(f"/v1/projects/{app_pid}", "PATCH", {"github_repository_id": repo_id})
                reg_res = {**reg_res, "linked_app": {"project_id": app_pid, "github_repository_id": linked.get("github_repository_id", repo_id)}}
            print(json.dumps(reg_res)); return
        if args.action == "ci-update":
            if not re.fullmatch(r"prj_[a-f0-9]{32}", args.project):
                raise ValueError("Invalid project ID")
            token = _read_private_github_token(args)
            if args.request is not None:
                if args.request.is_symlink() or not args.request.is_file() or args.request.stat().st_size > 14000:
                    raise ValueError("Bounded registration JSON file required")
                request = json.loads(args.request.read_text(encoding="utf-8"))
            else:
                if not args.repo or not args.name:
                    cur = client.call(f"/v1/ci/registrations/{args.project}")
                    args.repo = args.repo or cur.get("repository")
                    args.name = args.name or cur.get("name")
                request = _build_ci_register_request(args, token)
            print(json.dumps(client.call(f"/v1/ci/registrations/{args.project}", "PUT", {"request": request, "github_token": token}))); return
        if args.action == "ci-unregister":
            if not re.fullmatch(r"prj_[a-f0-9]{32}", args.project):
                raise ValueError("Invalid project ID")
            print(json.dumps(client.call(f"/v1/ci/registrations/{args.project}", "DELETE"))); return
        if args.action == "ci-oidc":
            if args.ci_oidc_action == "list":
                q = "?" + urllib.parse.urlencode({"workspace": args.workspace}) if args.workspace else ""
                print(json.dumps(client.call("/v1/ci/oidc" + q)))
                return
            if args.ci_oidc_action == "get":
                print(json.dumps(client.call(f"/v1/ci/oidc/{args.repository_id}")))
                return
            if args.ci_oidc_action == "delete":
                print(json.dumps(client.call(f"/v1/ci/oidc/{args.repository_id}", "DELETE")))
                return
            if args.ci_oidc_action == "set":
                repo_arg = args.repo or _infer_github_repo_from_git(Path("."))
                if not repo_arg:
                    raise ValueError("Specify --repo <owner>/<name> (could not infer from git origin)")
                gh_token = None
                if args.use_gh_auth or args.github_token_file is not None:
                    gh_token = _read_private_github_token(args)
                repo_id = args.repo_id
                if repo_id is None:
                    if gh_token:
                        gh_repo = _github_api_json(f"/repos/{repo_arg}", gh_token)
                        repo_id = gh_repo.get("id")
                        if isinstance(gh_repo.get("full_name"), str):
                            repo_arg = gh_repo["full_name"]
                    else:
                        existing = client.call("/v1/ci/oidc").get("enrollments") or []
                        matched = [e for e in existing if isinstance(e, dict) and str(e.get("repository", "")).lower() == repo_arg.lower()]
                        if len(matched) == 1:
                            repo_id = matched[0].get("repository_id")
                if type(repo_id) is not int or repo_id <= 0:
                    raise ValueError("Specify --repo-id or pass --use-gh-auth / --github-token-file to enroll OIDC")
                payload = {
                    "repository": repo_arg,
                    "enabled": not bool(args.disabled),
                    "allow_pr": bool(args.allow_pr),
                    "allowed_branches": list(dict.fromkeys(args.branches or ())),
                    **({"workspace": args.workspace} if args.workspace else {}),
                    **({"github_token": gh_token} if gh_token else {}),
                }
                res = client.call(f"/v1/ci/oidc/{repo_id}", "PUT", payload)
                if args.project:
                    pid, _ = resolve_target_project(client, args.project, None)
                    linked = client.call(f"/v1/projects/{pid}", "PATCH", {"github_repository_id": repo_id})
                    if isinstance(res, dict):
                        res = {
                            **res,
                            "linked_project": {
                                "project_id": pid,
                                "github_repository_id": linked.get("github_repository_id", repo_id),
                            },
                        }
                print(json.dumps(res))
                return
        if args.action == "secret-sets":
            act = args.secret_sets_action
            if act == "list":
                q = "?" + urllib.parse.urlencode({"workspace": args.workspace}) if args.workspace else ""
                print(json.dumps(client.call("/v1/secret-sets" + q)))
                return
            if act == "get":
                if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", args.name):
                    raise ValueError(f"Invalid secret set name: {args.name}")
                q = "?" + urllib.parse.urlencode({"workspace": args.workspace}) if args.workspace else ""
                print(json.dumps(client.call("/v1/secret-sets/" + args.name + q)))
                return
            if act == "set":
                if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", args.name):
                    raise ValueError(f"Invalid secret set name: {args.name}")
                has_meta = (
                    args.description is not None
                    or args.allow_repos is not None
                    or args.clear_allow_repos
                    or args.allow_pr is not None
                    or args.replace
                )
                has_secret_inputs = bool(args.env_file is not None or args.stdin_json or args.pairs)
                secret_map = _collect_cli_secrets(args, required=not has_meta) if (has_secret_inputs or not has_meta) else None
                body: dict = {}
                if args.workspace:
                    body["workspace"] = args.workspace
                if secret_map is not None:
                    body["secrets"] = secret_map
                elif args.replace:
                    body["secrets"] = {}
                if args.replace:
                    body["replace"] = True
                if args.description is not None:
                    body["description"] = args.description
                if args.clear_allow_repos:
                    body["allow_ci_repositories"] = []
                elif args.allow_repos is not None:
                    body["allow_ci_repositories"] = list(dict.fromkeys(args.allow_repos))
                if args.allow_pr is not None:
                    body["allow_pr_previews"] = bool(args.allow_pr)
                q = "?apply=true" if args.apply else ""
                req_key = (args.request_key or uuid.uuid4().hex) if args.apply else args.request_key
                print(json.dumps(client.call("/v1/secret-sets/" + args.name + q, "PUT", body, req_key)))
                return
            if act == "unset":
                if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", args.name):
                    raise ValueError(f"Invalid secret set name: {args.name}")
                for k in args.keys:
                    if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", k):
                        raise ValueError(f"Invalid secret name: {k}")
                params: dict[str, str] = {}
                if args.workspace:
                    params["workspace"] = args.workspace
                if args.apply:
                    params["apply"] = "true"
                q = ("?" + urllib.parse.urlencode(params)) if params else ""
                req_key = (args.request_key or uuid.uuid4().hex) if args.apply else args.request_key
                if len(args.keys) == 1:
                    res = client.call(f"/v1/secret-sets/{args.name}/{args.keys[0]}{q}", "DELETE", None, req_key)
                else:
                    body = {"unset": list(args.keys)}
                    if args.workspace:
                        body["workspace"] = args.workspace
                    q_put = "?apply=true" if args.apply else ""
                    res = client.call(f"/v1/secret-sets/{args.name}{q_put}", "PUT", body, req_key)
                print(json.dumps(res))
                return
            if act == "apply":
                if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", args.name):
                    raise ValueError(f"Invalid secret set name: {args.name}")
                q = "?" + urllib.parse.urlencode({"workspace": args.workspace}) if args.workspace else ""
                req_key = args.request_key or uuid.uuid4().hex
                print(json.dumps(client.call(f"/v1/secret-sets/{args.name}/apply{q}", "POST", None, req_key)))
                return
            if act == "delete":
                if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", args.name):
                    raise ValueError(f"Invalid secret set name: {args.name}")
                params = {}
                if args.workspace:
                    params["workspace"] = args.workspace
                if args.force:
                    params["force"] = "true"
                q = ("?" + urllib.parse.urlencode(params)) if params else ""
                print(json.dumps(client.call(f"/v1/secret-sets/{args.name}{q}", "DELETE")))
                return
            if act in ("attach", "detach"):
                for sn in args.names:
                    if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", sn):
                        raise ValueError(f"Invalid secret set name: {sn}")
                pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
                if act == "attach" and args.replace:
                    new_names = list(dict.fromkeys(args.names))
                else:
                    cur = client.call(f"/v1/projects/{pid}/secret-sets")
                    cur_names = [s["name"] for s in (cur.get("secret_sets") or []) if isinstance(s, dict) and s.get("name")]
                    if act == "attach":
                        new_names = list(dict.fromkeys([*cur_names, *args.names]))
                    else:
                        rm = set(args.names)
                        new_names = [n for n in cur_names if n not in rm]
                q = "?apply=true" if args.apply else ""
                req_key = (args.request_key or uuid.uuid4().hex) if args.apply else args.request_key
                print(json.dumps(client.call(f"/v1/projects/{pid}/secret-sets{q}", "PUT", {"secret_sets": new_names}, req_key)))
                return
        if args.action == "image":
            if args.image_action == "publish" and (args.archive is None) == (args.from_docker is None):
                raise ValueError("Specify either an archive path or --from-docker <image> (not both, not neither)")
            pid, _ = resolve_target_project(client, args.project, None if args.project else args.directory)
            if args.image_action == "publish":
                res = client.publish_image(
                    pid,
                    args.archive,
                    request_key=args.request_key,
                    resume=bool(args.resume),
                    poll_timeout=args.wait,
                    from_docker=args.from_docker,
                    platform=args.platform,
                )
                print(json.dumps(res))
                return
            if args.image_action == "receipt":
                if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", args.request_key):
                    raise ValueError("Invalid request key")
                print(json.dumps(client.call(f"/v1/projects/{pid}/images/requests/{args.request_key}")))
                return
        if args.action in ("whoami", "projects", "usage"):
            result = client.call("/v1/" + {"whoami": "me"}.get(args.action, args.action))
        elif args.action == "operation":
            if not args.id.startswith("op_") or not args.id[3:].isalnum():
                raise ValueError("Invalid operation ID")
            suffix = "/events" if args.events else ""
            if args.logs:
                suffix = "/logs?stage=" + args.logs + "&offset=" + str(args.offset)
            result = client.call("/v1/operations/" + args.id + suffix)
        elif args.action == "link":
            result = link_project(client, args.project, args.directory)
        elif args.action == 'retry-provision':
            result = retry_provision(client, args.directory, args.allow_lab)
        elif args.action in ("init", "create"):
            if args.action == "create":
                if args.project_name and args.name and args.project_name != args.name:
                    raise ValueError("Conflicting positional project name and --name")
                chosen_name = args.name or args.project_name
                if not chosen_name:
                    raise ValueError("Specify a project name (e.g. `pangea create my-app`)")
            else:
                chosen_name = args.name
            target = (args.directory / "pangea.yaml") if args.directory is not None else None
            if target is not None and (target.exists() or target.is_symlink()):
                raise ValueError("pangea.yaml exists; edit its explicit target instead of overwriting")
            me = client.call("/v1/me")
            body = {"name": chosen_name, "template": args.template, "profile": "internal-small"}
            if args.template == HTTP:
                if (args.cpu_m is None) != (args.memory_mib is None):
                    raise ValueError('Provide both --cpu-m and --memory-mib for an explicit allocation')
                if args.scratch_mib is not None and not (128 <= args.scratch_mib <= 32768):
                    raise ValueError('--scratch-mib must be between 128 and 32768')
                body['http'] = http_config({'port': args.http_port if args.http_port is not None else 8080,
                    'health_path': args.health_path if args.health_path is not None else '/',
                    'persistent_data': args.persistent_data if args.persistent_data is not None else False,
                    **({'storage_gib':args.storage_gib} if args.storage_gib is not None else {}),
                    **({'storage_class': args.storage_class} if args.storage_class is not None else {}),
                    **({'resources': {'cpu_m': args.cpu_m, 'memory_mib': args.memory_mib}} if args.cpu_m is not None else {}),
                    **({'scratch_mib': args.scratch_mib} if args.scratch_mib is not None else {}),
                    **({'rollout': args.rollout} if getattr(args, 'rollout', None) is not None else {}),
                    **({'session_only': True} if getattr(args, 'session_only', False) else {})})
                if getattr(args, "always_on", False):
                    body["idle_sleep"] = False
                # Recover a committed create before checking new-project quota.
                # This is a read/link, not a new mutation or an admission bypass.
                listing = client.call('/v1/projects').get('projects')
                if not isinstance(listing, list) or any(not isinstance(p, dict) for p in listing):
                    raise ValueError('Project listing is unconfirmed')
                matches = [p for p in listing if p.get('name') == chosen_name]
                if matches:
                    if (len(matches) != 1 or matches[0].get('workspace') != me.get('workspace')
                            or matches[0].get('template') != HTTP or not http_matches_request(matches[0].get('http'), body['http'])):
                        raise ValueError('Existing project name has conflicting ownership or immutable settings')
                    project = matches[0]
                    if args.directory is not None:
                        linked = link_project(client, project['id'], args.directory)
                        print(json.dumps({**project, **linked, 'recovered': True}))
                    else:
                        print(json.dumps({**project, 'recovered': True}))
                    return
                require_http_capability(me, args.allow_lab, action='create')
                if args.storage_gib is not None and args.storage_gib>1:
                    maximum=me.get('capabilities',{}).get('dockerfile_http',{}).get('persistent_gib_max',1)
                    if type(maximum) is not int or not args.storage_gib<=maximum<=256:
                        raise ValueError('This endpoint has not confirmed the requested persistent capacity')
            elif any(v is not None for v in (args.http_port, args.health_path, args.persistent_data, args.storage_gib, args.storage_class, args.cpu_m, args.memory_mib, args.scratch_mib, getattr(args, 'rollout', None))) or args.allow_lab or getattr(args, "always_on", False) or getattr(args, "session_only", False):
                raise ValueError('HTTP options apply only to dockerfile-http-v1')
            project = client.call("/v1/projects", "POST", body)
            if project.get('workspace') != me['workspace'] or project.get('template', DEFAULT) != args.template:
                raise ValueError('Created project differs from authenticated workspace/template')
            if target is not None:
                value = {"version": 1, "endpoint": client.endpoint, "workspace": me["workspace"], "project": project["id"],
                         "template": args.template, "profile": "internal-small"}
                if args.template == HTTP:
                    value['http'] = http_config(project.get('http'))
                    if not http_matches_request(project.get('http'), body['http']):
                        raise ValueError('Created HTTP configuration differs from the request')
                with target.open("x") as f:
                    yaml.safe_dump(value, f, sort_keys=False)
                result = {"config": str(target.resolve()), **project}
            else:
                result = project
        else:
            explicit_pid = getattr(args, "project", None)
            if explicit_pid is not None:
                if args.action in ("deploy", "restore"):
                    pid, current_proj = resolve_target_project(client, explicit_pid, None)
                    me = client.call("/v1/me") if args.action == "deploy" else None
                    target_ws = current_proj.get("workspace") or (me.get("workspace") if isinstance(me, dict) else None)
                    config = None
                else:
                    if not re.fullmatch(r"prj_[0-9a-f]{32}", explicit_pid):
                        raise ValueError("Invalid project ID")
                    pid = explicit_pid
                    config = None
                    target_ws = None
            else:
                config = _validate_linked_yaml(yaml.safe_load((args.directory / "pangea.yaml").read_text()))
                me = client.call("/v1/me")
                accessible = me.get("accessible_workspaces") if isinstance(me.get("accessible_workspaces"), list) else [me["workspace"]]
                if config["endpoint"] != client.endpoint or config["workspace"] not in accessible:
                    raise ValueError("Project target differs from authenticated profile; login to the intended endpoint/workspace")
                pid = config["project"]
                target_ws = config["workspace"]
                if not pid.startswith("prj_") or not pid[4:].isalnum():
                    raise ValueError("Invalid project ID")
            base = "/v1/projects/" + pid
            if args.action == "deploy":
                if args.wait < 0 or args.wait > 3600:
                    raise ValueError("--wait must be between 0 and 3600 seconds")
                current = client.call(base)
                tpl = config['template'] if config is not None else current.get('template', DEFAULT)
                if config is not None and current.get('template', DEFAULT) != config['template']:
                    raise ValueError('Local template differs from the existing project')
                if tpl == HTTP:
                    require_http_capability(me, args.allow_lab, action='deploy')
                    if config is not None and _immutable_http_config(current.get('http')) != _immutable_http_config(config['http']):
                        raise ValueError('Local HTTP configuration differs from the immutable project configuration')
                if args.image is not None:
                    if args.rebuild or args.dockerfile is not None or getattr(args, "strict_doctor", False):
                        raise ValueError("--image cannot be combined with --rebuild, --dockerfile, or --strict-doctor")
                    img_match = _PUBLISHED_IMAGE_RE.fullmatch(args.image.strip())
                    if not img_match or img_match.group(2) != pid:
                        raise ValueError(f"--image must reference a published digest for project {pid}")
                    image_ref = args.image.strip()
                    skipped = []
                    deploy_payload = {"image": image_ref}
                    receipt_target = {"image": image_ref}
                    key = ("image_deploy_" + hashlib.sha256(json.dumps(
                        [client.endpoint, target_ws, pid, image_ref],
                        separators=(",", ":")).encode()).hexdigest()) if args.resume else (args.request_key or uuid.uuid4().hex)
                else:
                    resolved_dockerfile = args.dockerfile if args.dockerfile is not None else ((config.get("dockerfile") if config else None) or "Dockerfile")
                    if tpl == HTTP:
                        from .doctor import DeployPreflightError, preflight_deploy_directory
                        try:
                            doctor_report = preflight_deploy_directory(
                                args.directory,
                                dockerfile=resolved_dockerfile,
                                skip=bool(getattr(args, "skip_doctor", False)),
                                strict=bool(getattr(args, "strict_doctor", False)),
                            )
                        except DeployPreflightError as exc:
                            print(
                                json.dumps({
                                    "doctor_preflight_failed": True,
                                    "errors": exc.report.get("errors", []),
                                    "warnings": exc.report.get("warnings", []),
                                    "recommendations": exc.report.get("recommendations", []),
                                }),
                                file=sys.stderr,
                            )
                            raise
                        if doctor_report and doctor_report.get("warnings"):
                            print(
                                json.dumps({
                                    "doctor_warnings": doctor_report["warnings"],
                                    "recommendations": doctor_report.get("recommendations", []),
                                }),
                                file=sys.stderr,
                            )
                    source_policy = me.get("source_profile") if isinstance(me, dict) and isinstance(me.get("source_profile"), dict) else None
                    data, skipped = snapshot(
                        args.directory,
                        template=tpl,
                        dockerfile=resolved_dockerfile,
                        policy=source_policy,
                    )
                    source = client.call(base + "/sources", "PUT", data)
                    deploy_payload = {"source": source["source"], **({"rebuild": True} if args.rebuild else {})}
                    receipt_target = {"source": source["source"], **({"rebuild": True} if args.rebuild else {})}
                    key = ("source_" + hashlib.sha256(json.dumps(
                        [client.endpoint, target_ws, pid, source["source"], *(["rebuild"] if args.rebuild else [])],
                        separators=(",", ":")).encode()).hexdigest()) if args.resume else (args.request_key or uuid.uuid4().hex)
                if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", key):
                    raise ValueError("Request key must contain 16–100 letters, digits, underscores or hyphens")
                # Persist enough information to poll/retry after a transport failure.
                receipts = path.parent / "requests"
                receipts.mkdir(parents=True, exist_ok=True, mode=0o700)
                request_file = receipts / (key + ".json")
                if request_file.exists():
                    previous = json.loads(request_file.read_text())
                    expected = {"endpoint": client.endpoint, "workspace": target_ws, "project": pid, **receipt_target}
                    if any(previous.get(k) != expected[k] for k in expected) or previous.get("rebuild", False) != args.rebuild:
                        raise ValueError("Request key belongs to a different source/image/target; use a new key for a new deployment")
                    print(json.dumps({"submitting": previous, "excluded_files": skipped}), file=sys.stderr)
                    result = client.call(
                        base + "/deploy",
                        "POST",
                        {**receipt_target, "generation": previous["generation"]},
                        key,
                    )
                elif args.request_key is not None:
                    receipt = {
                        "endpoint": client.endpoint,
                        "workspace": target_ws,
                        "project": pid,
                        **receipt_target,
                        "generation": current["generation"],
                        "request_key": key,
                    }
                    with request_file.open("x") as f:
                        f.write(json.dumps(receipt))
                    print(json.dumps({"submitting": receipt, "excluded_files": skipped}), file=sys.stderr)
                    result = client.call(
                        base + "/deploy",
                        "POST",
                        {**receipt_target, "generation": receipt["generation"]},
                        key,
                    )
                else:
                    from .previews import submit_deploy_resiliently

                    deploy_started = time.monotonic()
                    conflict_budget = max(args.wait, 600)

                    def _prepare_cli_deploy(_proj, attempt_body, attempt_key):
                        attempt_receipt = {
                            "endpoint": client.endpoint,
                            "workspace": target_ws,
                            "project": pid,
                            **({"source": attempt_body["source"]} if "source" in attempt_body else {"image": attempt_body["image"]}),
                            "generation": attempt_body["generation"],
                            "request_key": attempt_key,
                            **({"rebuild": True} if args.rebuild else {}),
                        }
                        with (receipts / (attempt_key + ".json")).open("x") as f:
                            f.write(json.dumps(attempt_receipt))
                        print(json.dumps({"submitting": attempt_receipt, "excluded_files": skipped}), file=sys.stderr)

                    def _cleanup_cli_conflict(attempt_key):
                        (receipts / (attempt_key + ".json")).unlink(missing_ok=True)

                    result = submit_deploy_resiliently(
                        client,
                        pid,
                        deploy_payload=deploy_payload,
                        started=deploy_started,
                        conflict_wait=conflict_budget,
                        stream_logs=bool(args.wait > 0),
                        err_stream=sys.stderr,
                        prepare_attempt=_prepare_cli_deploy,
                        on_conflict=_cleanup_cli_conflict,
                        reuse_key_fn=(lambda: key) if args.resume else None,
                        wait_for_provisioning=bool(args.wait > 0),
                    )
                if args.wait > 0:
                    from .previews import wait_operation
                    result = wait_operation(client, result, args.wait, stream_logs=True)
                if config is not None and config.get("waf") is not None:
                    from .waf_protection import validate_waf_config
                    waf_res = client.call(base + "/waf", "PUT", validate_waf_config(config["waf"]))
                    if isinstance(result, dict):
                        result = {**result, "waf_policy": waf_res}
            elif args.action in ("stop", "resume"):
                current = client.call(base)
                result = client.call(base + "/" + args.action, "POST", {"generation": current["generation"]}, args.request_key or uuid.uuid4().hex)
            elif args.action in ("backup", "restore"):
                payload = {"backup": args.backup_id} if args.action == "restore" else None
                result = client.call(base + "/" + args.action, "POST", payload, args.request_key or uuid.uuid4().hex)
            elif args.action == "secrets":
                proc = getattr(args, "process", None)
                if proc is not None and (not re.fullmatch(r"[a-z][a-z0-9-]{0,23}", proc) or proc in ("redis", "db", "access", "builder")):
                    raise ValueError(f"Invalid process name: {proc}")
                if args.secrets_action == "list":
                    q = "?" + urllib.parse.urlencode({"process": proc}) if proc is not None else ""
                    result = client.call(base + "/secrets" + q)
                elif args.secrets_action == "set":
                    secret_map = _collect_cli_secrets(args)
                    query = "?apply=true" if args.apply else ""
                    req_key = (args.request_key or uuid.uuid4().hex) if args.apply else args.request_key
                    body = {"secrets": secret_map}
                    if proc is not None:
                        body["process"] = proc
                    result = client.call(base + "/secrets" + query, "PUT", body, req_key)
                elif args.secrets_action == "unset":
                    for k in args.names:
                        if not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", k):
                            raise ValueError(f"Invalid secret name: {k}")
                    params = {}
                    if args.apply:
                        params["apply"] = "true"
                    if len(args.names) == 1 and proc is not None:
                        params["process"] = proc
                    query = ("?" + urllib.parse.urlencode(params)) if params else ""
                    req_key = (args.request_key or uuid.uuid4().hex) if args.apply else args.request_key
                    if len(args.names) == 1:
                        result = client.call(base + "/secrets/" + args.names[0] + query, "DELETE", None, req_key)
                    else:
                        body = {"unset": list(args.names)}
                        if proc is not None:
                            body["process"] = proc
                        result = client.call(base + "/secrets" + query, "PUT", body, req_key)
                else:
                    raise ValueError("Unknown secrets action")
            elif args.action == "ai":
                if args.ai_action == "status":
                    result = client.call(base + "/ai")
                elif args.ai_action == "enable":
                    apply = not args.no_apply
                    query = "?apply=true" if apply else "?apply=false"
                    req_key = (args.request_key or uuid.uuid4().hex) if apply else args.request_key
                    result = client.call(base + "/ai" + query, "PUT", {"rotate": bool(args.rotate), "apply": apply}, req_key)
                elif args.ai_action == "disable":
                    apply = not args.no_apply
                    query = "?apply=true" if apply else "?apply=false"
                    req_key = (args.request_key or uuid.uuid4().hex) if apply else args.request_key
                    result = client.call(base + "/ai" + query, "DELETE", None, req_key)
                else:
                    raise ValueError("Unknown ai action")
            elif args.action == "logs":
                if args.follow:
                    try:
                        follow_logs(
                            client,
                            base,
                            component=args.component,
                            tail=args.tail,
                            since=args.since,
                            previous=args.previous,
                        )
                    except KeyboardInterrupt:
                        pass
                    return
                query = build_logs_query(
                    component=args.component,
                    tail=args.tail,
                    since=args.since,
                    previous=args.previous,
                )
                result = fetch_logs_with_retry(client, base + "/logs" + query)
                if args.raw:
                    text = result.get("text") if isinstance(result, dict) else ""
                    if text:
                        sys.stdout.write(text if text.endswith("\n") else text + "\n")
                        sys.stdout.flush()
                    return
            else:
                result = client.call(base + "/" + args.action)
        print(json.dumps(result, ensure_ascii=False))
        if isinstance(result, dict) and result.get("status") in ("failed", "interrupted"):
            raise SystemExit(2)
    except (ValueError, RuntimeError, subprocess.SubprocessError, OSError, urllib.error.URLError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
