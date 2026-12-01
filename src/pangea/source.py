"""Bounded, regular-file-only source snapshots. No filesystem extraction primitives."""
import gzip
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile

from .config import MAX_EXPANDED, MAX_UPLOAD
from .store import Fault
from .templates import DEFAULT, HTTP, source_allowed

MAX_IGNORE_FILE_BYTES = 262_144
MAX_SQL_FILE_BYTES = 2 * 1024 * 1024
_SQL_DUMP_NAME_RE = re.compile(r"(?:^|[._-])(dump|backup|export|snapshot)(?:[._-]|$)", re.IGNORECASE)


def permitted(name, template=DEFAULT, artifacts=None):
    if not source_allowed(name, template):
        return False
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or path.as_posix() != name or any(p in ("..", ".") for p in path.parts) or "\\" in name or "\x00" in name:
        return False
    for index, part in enumerate(path.parts):
        view_override = index == 2 and path.parts[:3] == ("resources", "views", "vendor")
        if (part == "vendor" and not view_override) or part in {".git", "node_modules", ".ssh", ".aws", ".npmrc", ".pypirc", "kubeconfig"}:
            return False
        if (part == ".env" or part.startswith(".env.")) and part != ".env.example":
            return False
        lower = part.lower()
        if lower.endswith(".sql"):
            if template != HTTP or part != path.name or _SQL_DUMP_NAME_RE.search(path.stem):
                return False
        elif lower.endswith((".pem", ".key", ".kubeconfig", ".sqlite", ".sqlite3", ".tgz", ".tar", ".gz", ".zip", ".7z")):
            if not (artifacts and name in artifacts and part == path.name and lower.endswith((".gz", ".zip"))):
                return False
    if name.startswith(("storage/app/", "storage/logs/", "storage/framework/", "public/build/", "public/storage/")):
        return path.name == ".gitignore"
    return True


def validate_dockerfile_relpath(dockerfile: str) -> str:
    if not isinstance(dockerfile, str) or not dockerfile or "\\" in dockerfile or "\x00" in dockerfile:
        raise ValueError("Invalid Dockerfile path: expected a non-empty relative POSIX path")
    path = PurePosixPath(dockerfile)
    if (
        path.is_absolute()
        or not path.parts
        or path.as_posix() != dockerfile
        or any(part in ("..", ".") for part in path.parts)
    ):
        raise ValueError(f"Invalid Dockerfile path {dockerfile!r}: must be a normalized relative POSIX path")
    if not permitted(dockerfile, HTTP):
        raise ValueError(f"Invalid Dockerfile path {dockerfile!r}: path is excluded by security policy")
    return dockerfile


def _has_symlink_ancestor(path: Path, root: Path) -> bool:
    return any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents)


def _segment_to_regex(seg: str) -> str:
    out: list[str] = []
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if ch == "*":
            while i + 1 < n and seg[i + 1] == "*":
                i += 1
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            j = i + 1
            if j < n and seg[j] in ("!", "^"):
                j += 1
            if j < n and seg[j] == "]":
                j += 1
            while j < n and seg[j] != "]":
                j += 1
            if j < n:
                inner = seg[i + 1 : j]
                neg = ""
                if inner.startswith(("!", "^")):
                    neg = "^"
                    inner = inner[1:]
                inner = inner.replace("\\", "\\\\").replace("/", "")
                if inner:
                    out.append(f"[{neg}{inner}]")
                else:
                    out.append(re.escape(ch))
                i = j
            else:
                out.append(re.escape(ch))
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def _compile_ignore_pattern(raw_pattern: str) -> tuple[bool, re.Pattern[str]] | None:
    pat = raw_pattern
    dir_only = pat.endswith("/")
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.lstrip("/").rstrip("/")
    if not pat:
        return None
    raw_segments = [s for s in pat.split("/") if s and s != "."]
    if not raw_segments or ".." in raw_segments:
        return None
    segments: list[str] = []
    for seg in raw_segments:
        if seg == "**" and segments and segments[-1] == "**":
            continue
        segments.append(seg)
    if segments == ["**"]:
        return dir_only, re.compile(r"^.*$")
    parts: list[str] = ["^"]
    for idx, seg in enumerate(segments):
        if seg == "**":
            if idx == 0:
                parts.append("(?:.+/)?")
            elif idx == len(segments) - 1:
                parts.append("/.+")
            else:
                parts.append("/(?:.+/)?")
        else:
            if idx > 0 and segments[idx - 1] != "**":
                parts.append("/")
            parts.append(_segment_to_regex(seg))
    parts.append("$")
    return dir_only, re.compile("".join(parts))


def _parse_ignore_lines(text: str) -> list[tuple[bool, bool, re.Pattern[str]]]:
    rules: list[tuple[bool, bool, re.Pattern[str]]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        negate = stripped.startswith("!")
        if negate:
            stripped = stripped[1:].strip()
        if not stripped:
            continue
        compiled = _compile_ignore_pattern(stripped)
        if compiled is not None:
            dir_only, regex = compiled
            rules.append((negate, dir_only, regex))
    return rules


def _load_ignore_rules(root: Path) -> list[tuple[bool, bool, re.Pattern[str]]]:
    for filename in (".pangeaignore", ".dockerignore"):
        candidate = root / filename
        if candidate.is_symlink() or not candidate.exists():
            continue
        if candidate.is_file() and candidate.stat().st_size <= MAX_IGNORE_FILE_BYTES:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(candidate, flags), "rb") as f:
                raw = f.read(MAX_IGNORE_FILE_BYTES + 1)
            if len(raw) <= MAX_IGNORE_FILE_BYTES:
                return _parse_ignore_lines(raw.decode("utf-8", errors="replace"))
        break
    return []


def _is_ignored(name: str, rules: list[tuple[bool, bool, re.Pattern[str]]]) -> bool:
    if not rules:
        return False
    parts = name.split("/")
    parents = ["/".join(parts[:i]) for i in range(1, len(parts))]
    ignored = False
    for negate, dir_only, regex in rules:
        if negate != ignored:
            continue
        if dir_only:
            matched = any(regex.match(parent) for parent in parents)
        else:
            matched = bool(regex.match(name)) or any(regex.match(parent) for parent in parents)
        if matched:
            ignored = not negate
    return ignored


def inspect(data, destination=None, template=DEFAULT, *, policy=None):
    from .source_profile import envelope
    if policy is not None and template != HTTP:
        raise Fault(422, "INVALID_SOURCE_PROFILE", "Large source profiles apply only to HTTP apps")
    max_upload, max_expanded, artifacts = envelope(policy)
    if len(data) > max_upload:
        raise Fault(413, "SOURCE_TOO_LARGE", "Compressed snapshot exceeds the enrolled source limit")
    total, names = 0, set()
    try:
        # Bound all decompressed bytes, including PAX headers parsed before member checks.
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as zipped:
            expanded = zipped.read(max_expanded + 10 * 1024 * 1024 + 1)
            if len(expanded) > max_expanded + 10 * 1024 * 1024:
                raise Fault(413, "SOURCE_TOO_LARGE", "Decompressed archive exceeds limit")
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
            for member in archive:
                name = member.name
                if not permitted(name, template, artifacts) or name in names or not member.isfile() or len(names) >= 10000 or member.size < 0:
                    raise Fault(422, "UNSAFE_SOURCE", "Snapshot contains an unsafe path, duplicate, link or non-regular file")
                if name.lower().endswith(".sql") and member.size > MAX_SQL_FILE_BYTES:
                    raise Fault(422, "UNSAFE_SOURCE", "SQL file exceeds 2 MiB limit (database dumps must not be packaged in source)")
                total += member.size
                if total > max_expanded:
                    raise Fault(413, "SOURCE_TOO_LARGE", "Expanded snapshot exceeds the enrolled source limit")
                names.add(name)
                f = archive.extractfile(member)
                content = f.read(member.size + 1)
                if len(content) != member.size:
                    raise Fault(422, "INVALID_SOURCE", "Truncated source archive")
                if name in artifacts and hashlib.sha256(content).hexdigest() != artifacts[name]:
                    raise Fault(422, "UNAPPROVED_SOURCE_ARTIFACT", "Opaque asset differs from its approved content")
                if destination:
                    path = destination / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    # Destination must be a new private tree; never follow an existing symlink.
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        out.write(content)
                    path.chmod(0o700 if member.mode & 0o111 else 0o600)
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        raise Fault(422, "INVALID_SOURCE", "Invalid source archive") from exc
    if template == HTTP:
        if "Dockerfile" not in names:
            raise Fault(422, "UNSUPPORTED_APP", "Dockerfile is required at the snapshot root")
        return hashlib.sha256(data).hexdigest()
    if not {"artisan", "composer.json", "composer.lock", "package.json", "package-lock.json"} <= names:
        raise Fault(422, "UNSUPPORTED_APP", "The selected template requires a Laravel app with Composer and npm lockfiles")
    return hashlib.sha256(data).hexdigest()


def snapshot(root, template=DEFAULT, *, dockerfile: str = "Dockerfile", policy: dict | None = None):
    rel_df = validate_dockerfile_relpath(dockerfile)
    if template != HTTP and rel_df != "Dockerfile":
        raise ValueError("Custom Dockerfile path applies only to dockerfile-http-v1")
    if policy is not None and template != HTTP:
        raise Fault(422, "INVALID_SOURCE_PROFILE", "Large source profiles apply only to HTTP apps")
    if template == HTTP and policy is not None:
        from .source_profile import envelope
        max_upload, max_expanded, artifacts = envelope(policy)
    else:
        max_upload, max_expanded, artifacts = MAX_UPLOAD, MAX_EXPANDED, {}

    root = Path(root).resolve()
    top_path = Path(
        subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel"], text=True).strip()
    ).resolve()
    if top_path != root:
        if template != HTTP or root.is_symlink() or _has_symlink_ancestor(root, top_path):
            raise ValueError("Deploy from the application repository root")
        try:
            root.relative_to(top_path)
        except ValueError as exc:
            raise ValueError("Deploy from the application repository root") from exc
        if not (root / rel_df).is_file():
            raise ValueError("Deploy from the application repository root")

    df_path: Path | None = None
    if template == HTTP:
        df_path = root / rel_df
        if df_path.is_symlink() or _has_symlink_ancestor(df_path, root):
            raise ValueError(f"Dockerfile {rel_df!r} must be a regular file without symlinks")
        try:
            df_path.resolve().relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Dockerfile {rel_df!r} must resolve inside the repository root") from exc
        if not df_path.is_file():
            raise ValueError(f"Dockerfile not found: {rel_df}")

    ignore_rules = _load_ignore_rules(root)
    files = subprocess.check_output(["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard", "-z"]).decode().split("\0")
    skipped, total = [], 0
    limit_mib = max_expanded // (1024 * 1024)
    output = io.BytesIO()
    with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as zipped, tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        if template == HTTP and rel_df != "Dockerfile" and df_path is not None:
            with os.fdopen(os.open(df_path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as df_stream:
                df_size = os.fstat(df_stream.fileno()).st_size
                total += df_size
                if total > max_expanded:
                    raise ValueError(f"Source exceeds {limit_mib} MiB; check .gitignore or .dockerignore")
                df_info = tarfile.TarInfo("Dockerfile")
                df_info.size = df_size
                df_info.mode = 0o644
                archive.addfile(df_info, df_stream)

        file_set = set(files) - {""}
        if template == HTTP and rel_df == "Dockerfile" and "Dockerfile" not in file_set:
            file_set.add("Dockerfile")

        for name in sorted(file_set):
            if template == HTTP and rel_df != "Dockerfile" and name == "Dockerfile":
                skipped.append(name)
                continue
            path = root / name
            if not permitted(name, template, artifacts) or path.is_symlink() or _has_symlink_ancestor(path, root):
                skipped.append(name)
                continue
            if not (template == HTTP and rel_df == "Dockerfile" and name == "Dockerfile") and _is_ignored(name, ignore_rules):
                skipped.append(name)
                continue
            if not path.is_file():
                continue
            # O_NOFOLLOW also guards a last-moment replacement of the final path component.
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                fstat = os.fstat(f.fileno())
                if name.lower().endswith(".sql") and fstat.st_size > MAX_SQL_FILE_BYTES:
                    skipped.append(name)
                    continue
                total += fstat.st_size
                if total > max_expanded:
                    raise ValueError(f"Source exceeds {limit_mib} MiB; check .gitignore or .dockerignore")
                info = tarfile.TarInfo(name)
                info.size = fstat.st_size
                info.mode = 0o755 if fstat.st_mode & 0o111 else 0o644
                archive.addfile(info, f)
    data = output.getvalue()
    if len(data) > max_upload:
        raise Fault(413, "SOURCE_TOO_LARGE", "Compressed snapshot exceeds the enrolled source limit")
    inspect(data, template=template, policy=policy)
    return data, skipped
