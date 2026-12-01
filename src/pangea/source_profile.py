"""Operator-enrolled HTTP source envelopes; no runtime or credential grants.

Opaque archive assets are exact path/content approvals, never unpacked here.
The default source rules and build CPU/memory/cache/image bounds are unchanged.
"""
import json
from pathlib import PurePosixPath
import re
from .config import MAX_UPLOAD, MAX_EXPANDED
from .store import Fault, encoded

PREFIX = 'http-source-profile:'
PROFILE = 'large-assets-v1'
UPLOAD = MAX_UPLOAD
EXPANDED = MAX_EXPANDED


def validate(value):
    if (not isinstance(value, dict) or set(value) != {'version', 'profile', 'artifacts'}
            or value['version'] != 1 or type(value['version']) is not int
            or value['profile'] != PROFILE or not isinstance(value['artifacts'], dict)
            or len(value['artifacts']) > 16):
        raise ValueError('Explicit finite HTTP source profile required')
    for name, sha in value['artifacts'].items():
        if not isinstance(name, str):
            raise ValueError('Regular asset path required')
        path = PurePosixPath(name)
        if (not 1 <= len(name) <= 240
                or path.is_absolute() or path.as_posix() != name
                or any(p in ('.', '..', '.git', '.ssh', '.aws', 'vendor', 'node_modules')
                       or p.startswith('.env') for p in path.parts)
                or '\\' in name or '\x00' in name
                or not name.endswith(('.gz', '.zip'))
                or not isinstance(sha, str) or not re.fullmatch('[a-f0-9]{64}', sha)):
            raise ValueError('Regular asset paths and exact SHA256 values required')
    return value


def load(c, workspace):
    row = c.execute('SELECT value FROM settings WHERE key=%s', (PREFIX+workspace,)).fetchone()
    return validate(json.loads(row[0])) if row else None


def envelope(value):
    if value is None:
        return MAX_UPLOAD, MAX_EXPANDED, {}
    validate(value)
    return UPLOAD, EXPANDED, value['artifacts']


def enroll(store, workspace, value, reason):
    validate(value)
    if not isinstance(reason, str) or not 20 <= len(reason) <= 512:
        raise ValueError('Explicit operator reason required')
    with store.connect(True) as c:
        if not c.execute('SELECT 1 FROM workspaces WHERE id=%s', (workspace,)).fetchone():
            raise Fault(404, 'NOT_FOUND', 'Workspace not found')
        old = load(c, workspace)
        if old is not None and old != value:
            raise Fault(409, 'SOURCE_PROFILE_CHANGED', 'Retained sources require a separate profile migration')
        if old is None:
            if c.execute('SELECT 1 FROM projects WHERE workspace=%s', (workspace,)).fetchone():
                raise Fault(409, 'WORKSPACE_NOT_EMPTY', 'Enroll before creating HTTP applications')
            c.execute('INSERT INTO settings VALUES(%s,%s)', (PREFIX+workspace, encoded(value)))
            store.audit(c, 'administrator', workspace, 'source-profile.enroll', reason)
    return {'workspace': workspace, 'profile': PROFILE, 'created': old is None,
            'max_upload_bytes': UPLOAD, 'max_expanded_bytes': EXPANDED}
