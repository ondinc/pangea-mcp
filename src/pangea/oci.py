"""Validate a bounded, single-image OCI archive without extracting untrusted files."""
import hashlib
import json
import re
import tarfile

INDEX = 'application/vnd.oci.image.index.v1+json'
MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
LAYER = 'application/vnd.oci.image.layer.v1.tar+gzip'


def unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError('Duplicate JSON key')
        result[k] = v
    return result


def headers(path):
    # Reject extension records before tarfile can allocate an attacker-sized PAX payload.
    size = path.stat().st_size
    with path.open('rb') as f:
        count = 0
        while f.tell() < size:
            raw = f.read(512)
            if raw == b'\0'*512:
                if f.read(512) != b'\0'*512:
                    raise ValueError('Invalid tar terminator')
                while chunk := f.read(1024*1024):
                    if chunk.strip(b'\0'):
                        raise ValueError('Unexpected trailing archive data')
                return
            item = tarfile.TarInfo.frombuf(raw, 'utf-8', 'strict')
            if item.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE) or item.size < 0:
                raise ValueError('Extended or non-regular tar entries are unsupported')
            count += 1
            if count > 1026 or f.tell() + item.size > size:
                raise ValueError('Invalid tar bounds')
            f.seek((item.size + 511)//512*512, 1)
    raise ValueError('Missing tar terminator')


def validate(path):
    if path.stat().st_size > 1024**3:
        raise RuntimeError('OCI artifact exceeds 1 GiB')
    try:
        headers(path)
        with tarfile.open(path, 'r:') as archive:
            members, hashes = {}, {}
            for member in archive:
                name = member.name
                if member.isdir() and name in ('blobs', 'blobs/sha256'):
                    continue
                if (not member.isfile() or name in members or len(members) >= 1024
                        or not (name in ('index.json', 'oci-layout') or re.fullmatch(r'blobs/sha256/[0-9a-f]{64}', name))):
                    raise ValueError('Unsupported OCI archive entry')
                members[name] = member
                digest = hashlib.sha256()
                with archive.extractfile(member) as f:
                    for chunk in iter(lambda: f.read(1024*1024), b''):
                        digest.update(chunk)
                hashes[name] = digest.hexdigest()
                if name.startswith('blobs/') and hashes[name] != name.rsplit('/', 1)[1]:
                    raise ValueError('Blob checksum mismatch')

            def read(name):
                if members[name].size > 1024*1024:
                    raise ValueError('OCI metadata exceeds 1 MiB')
                return json.loads(archive.extractfile(members[name]).read(), object_pairs_hook=unique)

            used = {'index.json', 'oci-layout'}
            def descriptor(desc, media):
                if (not isinstance(desc, dict) or desc.get('mediaType') != media or desc.get('urls')
                        or not re.fullmatch(r'sha256:[0-9a-f]{64}', desc.get('digest', ''))
                        or type(desc.get('size')) is not int):
                    raise ValueError('Unsupported OCI descriptor')
                name = 'blobs/sha256/'+desc['digest'][7:]
                if members[name].size != desc['size']:
                    raise ValueError('Descriptor size mismatch')
                used.add(name)
                return name

            if read('oci-layout') != {'imageLayoutVersion': '1.0.0'}:
                raise ValueError('Unsupported OCI layout')
            index = read('index.json')
            if index.get('schemaVersion') != 2 or len(index['manifests']) != 1:
                raise ValueError('Exactly one OCI image is required')
            desc = index['manifests'][0]
            manifest = read(descriptor(desc, MANIFEST))
            if manifest.get('schemaVersion') != 2 or manifest.get('artifactType') or manifest.get('subject'):
                raise ValueError('Only runnable images are supported')
            config = read(descriptor(manifest['config'], CONFIG))
            if config.get('os') != 'linux' or config.get('architecture') not in ('amd64', 'arm64'):
                raise ValueError('Only Linux amd64/arm64 images are supported')
            for layer in manifest['layers']:
                descriptor(layer, LAYER)
            if len(config['rootfs']['diff_ids']) != len(manifest['layers']) or set(members) != used:
                raise ValueError('Unexpected artifact graph or layer count')
            return desc['digest']
    except (ValueError, KeyError, TypeError, UnicodeError, AttributeError, RecursionError, tarfile.TarError, OSError) as exc:
        raise RuntimeError('Invalid or unsupported OCI artifact') from exc
