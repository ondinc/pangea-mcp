"""Client-side execution contract. Never grants server admission or publication."""
import math
import re
import time


_DENIAL_REASON_MESSAGES = {
    'USAGE_CAP_REACHED': 'USAGE_CAP_REACHED: Monthly workspace usage cap reached; run pangea usage or pangea export',
    'WORKSPACE_SUSPENDED': 'WORKSPACE_SUSPENDED: Workspace compute and changes are suspended; pangea export remains available',
    'BENEFIT_UNAVAILABLE': 'BENEFIT_UNAVAILABLE: No active hosting plan is available for this workspace',
    'MAINTENANCE': 'MAINTENANCE: Platform maintenance is in progress; retry shortly',
    'WORKSPACE_NOT_READY': 'WORKSPACE_NOT_READY: Workspace isolation is still preparing; retry shortly',
    'LIMIT_EXCEEDED': 'LIMIT_EXCEEDED: Workspace shared runtime, build, or storage allowance is exhausted; inspect pangea usage or stop unused apps',
    'USAGE_UNAVAILABLE': 'USAGE_UNAVAILABLE: Workspace capacity or storage accounting is still reconciling; retry shortly',
    'HOSTING_NOT_READY': 'HOSTING_NOT_READY: Hosting runtime checks are refreshing; retry shortly',
    'RUNTIME_NOT_READY': 'RUNTIME_NOT_READY: Runtime safety observations are refreshing; retry shortly',
}


def require_http_capability(me, allow_lab=False, *, action='deploy', now=None):
    denied = 'Dockerfile HTTP admission is unavailable or unconfirmed for this workspace'
    if not isinstance(me, dict) or action not in ('create', 'deploy'):
        raise ValueError(denied)
    caps = me.get('capabilities')
    cap = caps.get('dockerfile_http') if isinstance(caps, dict) else None
    if not isinstance(cap, dict):
        raise ValueError(denied)
    fixed = {'template': 'dockerfile-http-v1', 'dockerfile': 'Dockerfile', 'build_context': '.',
             'port_default': 8080, 'persistent_mount': '/data', 'persistent_gib': 1}
    if any(type(cap.get(k)) is not type(v) or cap[k] != v for k, v in fixed.items()):
        raise ValueError(denied)
    if any(type(cap.get(k)) is not bool for k in ('public_https', 'backup_restore')):
        raise ValueError(denied)
    if 'persistent_gib_max' in cap and (type(cap['persistent_gib_max']) is not int or not 1<=cap['persistent_gib_max']<=256):
        raise ValueError(denied)
    # Legacy responses remain opt-in lab only. Unknown versions never downgrade.
    if 'version' not in cap:
        if cap.get('availability') != 'lab_only' or cap['public_https']:
            raise ValueError(denied)
        if not allow_lab:
            raise ValueError('Dockerfile HTTP is lab_only; --allow-lab acknowledges only an admitted disposable lab')
        return 'lab_only'
    clock = time.time() if now is None else now
    checked = cap.get('checked_at')
    if (type(cap['version']) is not int or cap['version'] != 2 or allow_lab
            or type(checked) not in (int, float) or not math.isfinite(checked)
            or type(clock) not in (int, float) or not math.isfinite(clock)
            or checked < 0 or clock < 0 or checked > clock + 5 or clock - checked > 120
            or not re.fullmatch(r'ws_[0-9a-f]{32}', str(me.get('workspace', '')))
            or cap.get('workspace_id') != me['workspace']
            or any(type(cap.get(k)) is not bool for k in ('create_allowed', 'deploy_allowed', 'lab_create_allowed'))
            or cap['lab_create_allowed']
            or 'project_limit' not in cap
            or (cap['project_limit'] is not None and (type(cap['project_limit']) is not int or cap['project_limit'] < 1))
            or type(cap.get('projects_reserved')) is not int or cap['projects_reserved'] < 0):
        raise ValueError(denied)
    reason_code = cap.get('reason_code')
    if (cap.get('workspace_state') != 'ready' or cap.get('availability') != 'available'
            or not cap['deploy_allowed'] or reason_code not in ('READY', 'QUOTA_EXCEEDED')):
        if isinstance(reason_code, str) and reason_code in _DENIAL_REASON_MESSAGES:
            raise ValueError(_DENIAL_REASON_MESSAGES[reason_code])
        raise ValueError(denied)
    if cap['create_allowed'] and ((cap['project_limit'] is not None and cap['projects_reserved'] >= cap['project_limit']) or cap['reason_code'] != 'READY'):
        raise ValueError(denied)
    if action == 'create' and not cap['create_allowed']:
        raise ValueError('New project admission is unavailable; preserve and inspect any existing project')
    # Project quota limits creation, not an update of an existing owned project.
    # public_https is a capability only; no URL or publication success is returned.
    return 'available'
