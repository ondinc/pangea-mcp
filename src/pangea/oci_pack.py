"""Normalize OCI and classic docker-save tar archives into Pangea's single-image USTAR OCI format."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile

from . import oci

SUPPORTED_PLATFORMS = ("linux/amd64", "linux/arm64")
_MAX_JSON_BYTES = 1024 * 1024  # 1 MiB
_MAX_MEMBERS = 4096
_MAX_MEMBER_BYTES = 4 * 1024**3  # 4 GiB
_MAX_INDEX_DEPTH = 2
_CHUNK_BYTES = 1024 * 1024

_OCI_INDEX_MEDIA = oci.INDEX
_DOCKER_LIST_MEDIA = "application/vnd.docker.distribution.manifest.list.v2+json"
_INDEX_MEDIA_TYPES = frozenset({_OCI_INDEX_MEDIA, _DOCKER_LIST_MEDIA})

_OCI_MANIFEST_MEDIA = oci.MANIFEST
_DOCKER_MANIFEST_MEDIA = "application/vnd.docker.distribution.manifest.v2+json"
_MANIFEST_MEDIA_TYPES = frozenset({_OCI_MANIFEST_MEDIA, _DOCKER_MANIFEST_MEDIA})

_OCI_CONFIG_MEDIA = oci.CONFIG
_DOCKER_CONFIG_MEDIA = "application/vnd.docker.container.image.v1+json"
_CONFIG_MEDIA_TYPES = frozenset({_OCI_CONFIG_MEDIA, _DOCKER_CONFIG_MEDIA})

_GZIP_LAYER_MEDIA_TYPES = frozenset({
    oci.LAYER,
    "application/vnd.docker.image.rootfs.diff.tar.gzip",
})
_UNCOMPRESSED_LAYER_MEDIA_TYPES = frozenset({
    "application/vnd.oci.image.layer.v1.tar",
    "application/vnd.docker.image.rootfs.diff.tar",
})
_SHA256_DIGEST_RE = re.compile(r"sha256:([0-9a-f]{64})")


def _validate_platform(platform: str) -> str:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(
            f"Unsupported platform {platform!r}; expected one of: {', '.join(SUPPORTED_PLATFORMS)}"
        )
    return platform.split("/", 1)[1]


def _validate_regular_file(path: Path | str, label: str) -> Path:
    resolved = Path(path).expanduser()
    if resolved.is_symlink() or not resolved.is_file():
        raise ValueError(f"{label} must be a regular non-symlink file: {resolved}")
    return resolved


def _normalize_tar_path(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError(f"Invalid archive member name: {name!r}")
    if name.startswith("/"):
        raise ValueError(f"Absolute archive member path is not allowed: {name!r}")
    clean = name
    while clean.startswith("./"):
        clean = clean[2:]
    if not clean or clean == ".":
        return ""
    parts = PurePosixPath(clean).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe archive member path: {name!r}")
    return "/".join(parts)


def _read_json_bytes(raw: bytes, label: str) -> object:
    if len(raw) > _MAX_JSON_BYTES:
        raise ValueError(f"OCI metadata {label} exceeds 1 MiB")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=oci.unique)
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"Invalid JSON in {label}: {exc}") from exc


def _index_tar_members(tar: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    members: dict[str, tarfile.TarInfo] = {}
    hardlinks: list[tuple[str, str]] = []
    count = 0
    for member in tar:
        count += 1
        if count > _MAX_MEMBERS:
            raise ValueError(f"Archive exceeds maximum member limit ({_MAX_MEMBERS})")
        if member.isdir():
            continue
        if member.size < 0 or member.size > _MAX_MEMBER_BYTES:
            raise ValueError(f"Archive member exceeds safe size bounds: {member.name!r}")
        clean = _normalize_tar_path(member.name)
        if not clean:
            continue
        if member.isfile():
            if clean in members:
                raise ValueError(f"Duplicate archive member: {clean}")
            members[clean] = member
        elif member.islnk():
            target = _normalize_tar_path(member.linkname)
            if not target:
                raise ValueError(f"Invalid hardlink target for {clean}: {member.linkname!r}")
            hardlinks.append((clean, target))
        else:
            raise ValueError(f"Unsupported non-regular archive entry: {member.name!r}")
    for clean, target in hardlinks:
        if clean in members:
            raise ValueError(f"Duplicate archive member: {clean}")
        if target not in members:
            raise ValueError(f"Hardlink target not found in archive: {clean} -> {target}")
        members[clean] = members[target]
    return members


def _read_member_bytes(
    tar: tarfile.TarFile,
    members: dict[str, tarfile.TarInfo],
    name: str,
    *,
    max_bytes: int = _MAX_JSON_BYTES,
    expected_sha256: str | None = None,
) -> bytes:
    member = members.get(name)
    if member is None:
        raise ValueError(f"Missing required archive entry: {name}")
    if member.size > max_bytes:
        raise ValueError(f"Archive entry {name} exceeds {max_bytes} bytes")
    stream = tar.extractfile(member)
    if stream is None:
        raise ValueError(f"Unable to read archive entry: {name}")
    with stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Archive entry {name} exceeds {max_bytes} bytes")
    if expected_sha256 is not None:
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected_sha256:
            raise ValueError(f"Blob checksum mismatch for {name}")
    return data


def _parse_sha256_descriptor(
    desc: object,
    *,
    expected_media_types: frozenset[str],
    label: str,
) -> tuple[str, str, int | None]:
    if not isinstance(desc, dict):
        raise ValueError(f"Invalid {label} descriptor")
    media_type = desc.get("mediaType")
    if media_type not in expected_media_types:
        raise ValueError(f"Unsupported {label} mediaType: {media_type!r}")
    digest = desc.get("digest", "")
    match = _SHA256_DIGEST_RE.fullmatch(digest) if isinstance(digest, str) else None
    if not match:
        raise ValueError(f"Unsupported {label} digest: {digest!r}")
    size = desc.get("size")
    if size is not None and (type(size) is not int or size < 0):
        raise ValueError(f"Invalid {label} descriptor size: {size!r}")
    return match.group(1), f"blobs/sha256/{match.group(1)}", size


def _is_attestation_or_non_runnable_descriptor(desc: dict) -> bool:
    annotations = desc.get("annotations")
    if isinstance(annotations, dict) and annotations.get("vnd.docker.reference.type") == "attestation-manifest":
        return True
    plat = desc.get("platform")
    if isinstance(plat, dict) and plat.get("os") == "unknown":
        return True
    if desc.get("artifactType"):
        return True
    return False


def _collect_manifest_descriptors(
    tar: tarfile.TarFile,
    members: dict[str, tarfile.TarInfo],
    descriptors: list,
    *,
    depth: int = 0,
) -> list[tuple[dict, str, str]]:
    found: list[tuple[dict, str, str]] = []
    for desc in descriptors:
        if not isinstance(desc, dict):
            raise ValueError("Invalid OCI index manifest entry")
        if _is_attestation_or_non_runnable_descriptor(desc):
            continue
        media_type = desc.get("mediaType")
        if media_type in _INDEX_MEDIA_TYPES:
            if depth >= _MAX_INDEX_DEPTH:
                raise ValueError(f"OCI index nesting exceeds maximum depth {_MAX_INDEX_DEPTH}")
            hex_digest, blob_name, expected_size = _parse_sha256_descriptor(
                desc,
                expected_media_types=_INDEX_MEDIA_TYPES,
                label="OCI index",
            )
            member = members.get(blob_name)
            if member is None:
                raise ValueError(f"Missing OCI nested index blob: {blob_name}")
            if expected_size is not None and member.size != expected_size:
                raise ValueError(f"OCI index descriptor size mismatch for {blob_name}")
            raw = _read_member_bytes(tar, members, blob_name, expected_sha256=hex_digest)
            nested = _read_json_bytes(raw, blob_name)
            if not isinstance(nested, dict) or not isinstance(nested.get("manifests"), list):
                raise ValueError(f"Invalid nested OCI index JSON in {blob_name}")
            found.extend(
                _collect_manifest_descriptors(
                    tar,
                    members,
                    nested["manifests"],
                    depth=depth + 1,
                )
            )
        elif media_type in _MANIFEST_MEDIA_TYPES:
            hex_digest, blob_name, expected_size = _parse_sha256_descriptor(
                desc,
                expected_media_types=_MANIFEST_MEDIA_TYPES,
                label="OCI manifest",
            )
            member = members.get(blob_name)
            if member is None:
                raise ValueError(f"Missing OCI manifest blob: {blob_name}")
            if expected_size is not None and member.size != expected_size:
                raise ValueError(f"OCI manifest descriptor size mismatch for {blob_name}")
            found.append((desc, blob_name, hex_digest))
        else:
            raise ValueError(f"Unsupported OCI descriptor mediaType: {media_type!r}")
    return found


class _HashingWriter:
    """File-like wrapper tracking written byte count and SHA-256 while streaming."""

    def __init__(self, target) -> None:
        self._target = target
        self._hasher = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        written = self._target.write(data)
        view = memoryview(data)[:written]
        self._hasher.update(view)
        self.size += written
        return written

    def flush(self) -> None:
        self._target.flush()

    def tell(self) -> int:
        return self.size

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


def _copy_gzip_blob(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    blob_dir: Path,
    *,
    expected_sha256: str | None = None,
    prefix_bytes: bytes = b"",
    already_opened_stream=None,
) -> tuple[Path, str, int]:
    tmp_file = tempfile.NamedTemporaryFile(dir=blob_dir, prefix="layer-", suffix=".tar.gz", delete=False)
    tmp_path = Path(tmp_file.name)
    hasher = hashlib.sha256()
    total = 0
    try:
        with tmp_file:
            if prefix_bytes:
                tmp_file.write(prefix_bytes)
                hasher.update(prefix_bytes)
                total += len(prefix_bytes)
            stream = already_opened_stream if already_opened_stream is not None else tar.extractfile(member)
            if stream is None:
                raise ValueError(f"Unable to read layer member: {member.name}")
            with stream:
                while chunk := stream.read(_CHUNK_BYTES):
                    tmp_file.write(chunk)
                    hasher.update(chunk)
                    total += len(chunk)
        actual_hex = hasher.hexdigest()
        if expected_sha256 is not None and actual_hex != expected_sha256:
            raise ValueError(f"Layer blob checksum mismatch for {member.name}")
        return tmp_path, actual_hex, total
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _gzip_compress_blob(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    blob_dir: Path,
    *,
    expected_uncompressed_sha256: str | None = None,
    prefix_bytes: bytes = b"",
    already_opened_stream=None,
) -> tuple[Path, str, int]:
    tmp_file = tempfile.NamedTemporaryFile(dir=blob_dir, prefix="layer-", suffix=".tar.gz", delete=False)
    tmp_path = Path(tmp_file.name)
    raw_hasher = hashlib.sha256() if expected_uncompressed_sha256 is not None else None
    try:
        with tmp_file:
            hw = _HashingWriter(tmp_file)
            with gzip.GzipFile(fileobj=hw, mode="wb", compresslevel=1, mtime=0) as gz:
                if prefix_bytes:
                    gz.write(prefix_bytes)
                    if raw_hasher is not None:
                        raw_hasher.update(prefix_bytes)
                stream = already_opened_stream if already_opened_stream is not None else tar.extractfile(member)
                if stream is None:
                    raise ValueError(f"Unable to read layer member: {member.name}")
                with stream:
                    while chunk := stream.read(_CHUNK_BYTES):
                        gz.write(chunk)
                        if raw_hasher is not None:
                            raw_hasher.update(chunk)
        if raw_hasher is not None and raw_hasher.hexdigest() != expected_uncompressed_sha256:
            raise ValueError(f"Uncompressed layer checksum mismatch for {member.name}")
        return tmp_path, hw.hexdigest(), hw.size
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_ustar_oci_archive(
    dst_path: Path,
    *,
    config_bytes: bytes,
    manifest_bytes: bytes,
    index_bytes: bytes,
    layer_blobs: dict[str, Path],
) -> Path:
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(dir=dst_path.parent, prefix=".oci-norm-", suffix=".tar")
    os.close(tmp_fd)
    tmp_dst = Path(tmp_name)

    def add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
        info = tarfile.TarInfo(name=name)
        info.type = tarfile.REGTYPE
        info.size = len(data)
        info.mode = 0o644
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        info.mtime = 0
        tar.addfile(info, io.BytesIO(data))

    def add_file(tar: tarfile.TarFile, name: str, path: Path) -> None:
        info = tarfile.TarInfo(name=name)
        info.type = tarfile.REGTYPE
        info.size = path.stat().st_size
        info.mode = 0o644
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        info.mtime = 0
        with path.open("rb") as f:
            tar.addfile(info, f)

    try:
        config_hex = hashlib.sha256(config_bytes).hexdigest()
        manifest_hex = hashlib.sha256(manifest_bytes).hexdigest()
        layout_bytes = json.dumps({"imageLayoutVersion": "1.0.0"}, separators=(",", ":")).encode("utf-8")
        written: set[str] = set()
        with tarfile.open(tmp_dst, "w", format=tarfile.USTAR_FORMAT) as out_tar:
            add_bytes(out_tar, "oci-layout", layout_bytes)
            add_bytes(out_tar, "index.json", index_bytes)
            for name, payload in (
                (f"blobs/sha256/{config_hex}", config_bytes),
                (f"blobs/sha256/{manifest_hex}", manifest_bytes),
            ):
                if name not in written:
                    add_bytes(out_tar, name, payload)
                    written.add(name)
            for blob_name, blob_path in layer_blobs.items():
                if blob_name not in written:
                    add_file(out_tar, blob_name, blob_path)
                    written.add(blob_name)
        os.replace(tmp_dst, dst_path)
        return dst_path
    except BaseException:
        tmp_dst.unlink(missing_ok=True)
        raise


def _finalize_normalized_archive(
    dst_path: Path,
    *,
    config_bytes: bytes,
    target_arch: str,
    layer_descriptors: list[dict],
    layer_blobs: dict[str, Path],
) -> tuple[Path, str]:
    config_hex = hashlib.sha256(config_bytes).hexdigest()
    manifest = {
        "schemaVersion": 2,
        "mediaType": oci.MANIFEST,
        "config": {
            "mediaType": oci.CONFIG,
            "digest": f"sha256:{config_hex}",
            "size": len(config_bytes),
        },
        "layers": layer_descriptors,
    }
    manifest_bytes = json.dumps(manifest, separators=(",", ":")).encode("utf-8")
    manifest_hex = hashlib.sha256(manifest_bytes).hexdigest()
    index = {
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": oci.MANIFEST,
                "digest": f"sha256:{manifest_hex}",
                "size": len(manifest_bytes),
                "platform": {"architecture": target_arch, "os": "linux"},
            }
        ],
    }
    index_bytes = json.dumps(index, separators=(",", ":")).encode("utf-8")
    _write_ustar_oci_archive(
        dst_path,
        config_bytes=config_bytes,
        manifest_bytes=manifest_bytes,
        index_bytes=index_bytes,
        layer_blobs=layer_blobs,
    )
    digest = oci.validate(dst_path)
    return dst_path, digest


def _normalize_oci_layout(
    tar: tarfile.TarFile,
    members: dict[str, tarfile.TarInfo],
    dst_path: Path,
    *,
    platform: str,
    target_arch: str,
    blob_dir: Path,
) -> tuple[Path, str]:
    layout = _read_json_bytes(_read_member_bytes(tar, members, "oci-layout"), "oci-layout")
    if layout != {"imageLayoutVersion": "1.0.0"}:
        raise ValueError("Unsupported OCI layout version; expected imageLayoutVersion 1.0.0")
    index_doc = _read_json_bytes(_read_member_bytes(tar, members, "index.json"), "index.json")
    if not isinstance(index_doc, dict) or not isinstance(index_doc.get("manifests"), list):
        raise ValueError("Invalid OCI index.json")

    candidates = _collect_manifest_descriptors(tar, members, index_doc["manifests"], depth=0)
    available_platforms: list[str] = []
    selected: tuple[dict, dict, bytes] | None = None

    for _desc, manifest_blob, manifest_hex in candidates:
        manifest = _read_json_bytes(
            _read_member_bytes(tar, members, manifest_blob, expected_sha256=manifest_hex),
            manifest_blob,
        )
        if not isinstance(manifest, dict):
            raise ValueError(f"Invalid OCI manifest JSON in {manifest_blob}")
        if manifest.get("artifactType") or manifest.get("subject"):
            continue
        if manifest.get("schemaVersion") != 2 or not isinstance(manifest.get("layers"), list):
            raise ValueError(f"Unsupported OCI manifest structure in {manifest_blob}")
        cfg_hex, cfg_blob, cfg_size = _parse_sha256_descriptor(
            manifest.get("config"),
            expected_media_types=_CONFIG_MEDIA_TYPES,
            label="OCI config",
        )
        cfg_member = members.get(cfg_blob)
        if cfg_member is None:
            raise ValueError(f"Missing OCI config blob: {cfg_blob}")
        if cfg_size is not None and cfg_member.size != cfg_size:
            raise ValueError(f"OCI config descriptor size mismatch for {cfg_blob}")
        config_bytes = _read_member_bytes(tar, members, cfg_blob, expected_sha256=cfg_hex)
        config = _read_json_bytes(config_bytes, cfg_blob)
        if not isinstance(config, dict):
            raise ValueError(f"Invalid OCI config JSON in {cfg_blob}")
        cfg_os = config.get("os")
        cfg_arch = config.get("architecture")
        plat_label = f"{cfg_os}/{cfg_arch}" if cfg_os and cfg_arch else "unknown"
        if plat_label not in available_platforms:
            available_platforms.append(plat_label)
        if selected is None and cfg_os == "linux" and cfg_arch == target_arch:
            selected = (manifest, config, config_bytes)

    if selected is None:
        avail_text = ", ".join(available_platforms) if available_platforms else "none"
        raise ValueError(
            f"Requested platform {platform!r} not found in OCI archive (available platforms: {avail_text})"
        )

    manifest, config, config_bytes = selected
    rootfs = config.get("rootfs")
    diff_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
    layers = manifest["layers"]
    if not isinstance(diff_ids, list) or len(diff_ids) != len(layers):
        raise ValueError("OCI config rootfs.diff_ids count does not match manifest layers")

    layer_descriptors: list[dict] = []
    layer_blobs: dict[str, Path] = {}
    for layer_desc in layers:
        if not isinstance(layer_desc, dict):
            raise ValueError("Invalid OCI layer descriptor")
        media_type = layer_desc.get("mediaType")
        digest = layer_desc.get("digest", "")
        match = _SHA256_DIGEST_RE.fullmatch(digest) if isinstance(digest, str) else None
        if not match:
            raise ValueError(f"Unsupported layer digest: {digest!r}")
        expected_hex = match.group(1)
        blob_name = f"blobs/sha256/{expected_hex}"
        member = members.get(blob_name)
        if member is None:
            raise ValueError(f"Missing OCI layer blob: {blob_name}")
        desc_size = layer_desc.get("size")
        if desc_size is not None and (type(desc_size) is not int or member.size != desc_size):
            raise ValueError(f"Layer descriptor size mismatch for {blob_name}")

        if media_type in _GZIP_LAYER_MEDIA_TYPES:
            blob_path, gz_hex, gz_size = _copy_gzip_blob(
                tar,
                member,
                blob_dir,
                expected_sha256=expected_hex,
            )
        elif media_type in _UNCOMPRESSED_LAYER_MEDIA_TYPES:
            blob_path, gz_hex, gz_size = _gzip_compress_blob(
                tar,
                member,
                blob_dir,
                expected_uncompressed_sha256=expected_hex,
            )
        else:
            raise ValueError(
                f"Unsupported OCI layer mediaType {media_type!r}; rebuild or export with gzip compression (compression=gzip)"
            )

        out_blob_name = f"blobs/sha256/{gz_hex}"
        layer_blobs.setdefault(out_blob_name, blob_path)
        layer_descriptors.append({
            "mediaType": oci.LAYER,
            "digest": f"sha256:{gz_hex}",
            "size": gz_size,
        })

    return _finalize_normalized_archive(
        dst_path,
        config_bytes=config_bytes,
        target_arch=target_arch,
        layer_descriptors=layer_descriptors,
        layer_blobs=layer_blobs,
    )


def _normalize_docker_save(
    tar: tarfile.TarFile,
    members: dict[str, tarfile.TarInfo],
    dst_path: Path,
    *,
    platform: str,
    target_arch: str,
    blob_dir: Path,
) -> tuple[Path, str]:
    manifest_entries = _read_json_bytes(_read_member_bytes(tar, members, "manifest.json"), "manifest.json")
    if not isinstance(manifest_entries, list) or len(manifest_entries) != 1:
        count = len(manifest_entries) if isinstance(manifest_entries, list) else "invalid"
        raise ValueError(f"Classic docker-save archive must contain exactly 1 image entry (found {count})")
    entry = manifest_entries[0]
    if not isinstance(entry, dict) or not isinstance(entry.get("Config"), str) or not isinstance(entry.get("Layers"), list):
        raise ValueError("Invalid docker-save manifest.json entry")

    cfg_name = _normalize_tar_path(entry["Config"])
    config_bytes = _read_member_bytes(tar, members, cfg_name)
    config = _read_json_bytes(config_bytes, cfg_name)
    if not isinstance(config, dict):
        raise ValueError(f"Invalid docker-save config JSON in {cfg_name}")
    cfg_os = config.get("os")
    cfg_arch = config.get("architecture")
    if cfg_os != "linux" or cfg_arch != target_arch:
        raise ValueError(
            f"Requested platform {platform!r} does not match docker-save image platform '{cfg_os}/{cfg_arch}'"
        )

    rootfs = config.get("rootfs")
    diff_ids = rootfs.get("diff_ids") if isinstance(rootfs, dict) else None
    raw_layers = entry["Layers"]
    if not isinstance(diff_ids, list) or len(diff_ids) != len(raw_layers):
        raise ValueError("Docker-save config rootfs.diff_ids count does not match Layers count")

    layer_descriptors: list[dict] = []
    layer_blobs: dict[str, Path] = {}
    for raw_layer in raw_layers:
        if not isinstance(raw_layer, str):
            raise ValueError("Invalid layer path in docker-save manifest.json")
        layer_name = _normalize_tar_path(raw_layer)
        member = members.get(layer_name)
        if member is None:
            raise ValueError(f"Missing docker-save layer entry: {layer_name}")
        stream = tar.extractfile(member)
        if stream is None:
            raise ValueError(f"Unable to read docker-save layer: {layer_name}")
        with stream:
            magic = stream.read(2)
            if magic == b"\x1f\x8b":
                blob_path, gz_hex, gz_size = _copy_gzip_blob(
                    tar,
                    member,
                    blob_dir,
                    prefix_bytes=magic,
                    already_opened_stream=stream,
                )
            else:
                blob_path, gz_hex, gz_size = _gzip_compress_blob(
                    tar,
                    member,
                    blob_dir,
                    prefix_bytes=magic,
                    already_opened_stream=stream,
                )
        out_blob_name = f"blobs/sha256/{gz_hex}"
        layer_blobs.setdefault(out_blob_name, blob_path)
        layer_descriptors.append({
            "mediaType": oci.LAYER,
            "digest": f"sha256:{gz_hex}",
            "size": gz_size,
        })

    return _finalize_normalized_archive(
        dst_path,
        config_bytes=config_bytes,
        target_arch=target_arch,
        layer_descriptors=layer_descriptors,
        layer_blobs=layer_blobs,
    )


def normalize_oci_archive(
    src_path: Path,
    dst_path: Path,
    *,
    platform: str = "linux/amd64",
) -> tuple[Path, str]:
    """Normalize an OCI or classic docker-save archive into Pangea's single-image USTAR OCI format."""
    target_arch = _validate_platform(platform)
    src = _validate_regular_file(src_path, "OCI image archive")
    dst = Path(dst_path)

    # Fast path: already-valid USTAR OCI archive matching the requested platform needs no repacking.
    try:
        digest = oci.validate(src)
    except RuntimeError:
        digest = None
    if digest is not None:
        with tarfile.open(src, "r:") as fast_tar:
            index_data = _read_json_bytes(
                fast_tar.extractfile("index.json").read(_MAX_JSON_BYTES + 1),
                "index.json",
            )
            manifest_name = "blobs/sha256/" + index_data["manifests"][0]["digest"][7:]
            manifest_data = _read_json_bytes(
                fast_tar.extractfile(manifest_name).read(_MAX_JSON_BYTES + 1),
                manifest_name,
            )
            config_name = "blobs/sha256/" + manifest_data["config"]["digest"][7:]
            config_data = _read_json_bytes(
                fast_tar.extractfile(config_name).read(_MAX_JSON_BYTES + 1),
                config_name,
            )
            if config_data.get("os") == "linux" and config_data.get("architecture") == target_arch:
                return src, digest

    with tempfile.TemporaryDirectory(prefix="pangea-oci-blobs-") as blob_tmp:
        blob_dir = Path(blob_tmp)
        try:
            with tarfile.open(src, "r:*") as tar:
                members = _index_tar_members(tar)
                if "oci-layout" in members and "index.json" in members:
                    return _normalize_oci_layout(
                        tar,
                        members,
                        dst,
                        platform=platform,
                        target_arch=target_arch,
                        blob_dir=blob_dir,
                    )
                if "manifest.json" in members:
                    return _normalize_docker_save(
                        tar,
                        members,
                        dst,
                        platform=platform,
                        target_arch=target_arch,
                        blob_dir=blob_dir,
                    )
                raise ValueError(
                    "Unsupported archive format: expected OCI layout (oci-layout + index.json) or docker-save (manifest.json)"
                )
        except (tarfile.TarError, EOFError) as exc:
            raise ValueError(f"Invalid or corrupted tar archive {src}: {exc}") from exc


def export_docker_image(
    image_ref: str,
    dst_path: Path,
    *,
    platform: str = "linux/amd64",
) -> tuple[Path, str]:
    """Export a local Docker image tag via `docker save` and normalize it for Pangea."""
    _validate_platform(platform)
    if not isinstance(image_ref, str):
        raise ValueError("Docker image reference must be a non-empty string")
    ref = image_ref.strip()
    if not ref or ref.startswith("-") or any(ord(ch) < 32 for ch in ref):
        raise ValueError("Docker image reference must be non-empty and must not start with '-'")
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise RuntimeError("docker CLI not found in PATH; install Docker or pass an archive path")

    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    raw_fd, raw_name = tempfile.mkstemp(dir=dst.parent, prefix=".docker-save-", suffix=".tar")
    os.close(raw_fd)
    raw_tar = Path(raw_name)
    try:
        subprocess.run([docker_bin, "save", "-o", str(raw_tar), ref], check=True)
        resolved_path, digest = normalize_oci_archive(raw_tar, dst, platform=platform)
        if resolved_path != dst:
            os.replace(resolved_path, dst)
        return dst, digest
    finally:
        raw_tar.unlink(missing_ok=True)
