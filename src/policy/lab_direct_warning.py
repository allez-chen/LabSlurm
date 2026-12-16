"""Owner-only unmanaged GPU warning. No mail, job changes or public API fields."""

import math
import re
import time

# Only explicitly allowed, non-disruptive scheduler upgrades qualify.
UPGRADE = re.compile(
    r'(?:(?:waiting_)?(?:[0-9]+g(?:i)?b_)?(?:shards?|partition)_upgrade'
    r'|applying_(?:[0-9]+g(?:i)?b_)?shards?|upgrade_(?:shards?|partition))'
)
MAX_AGE = 60


def exempt(state, reason):
    if state.rstrip('*~+#%$@!^-') not in ('drng', 'drain', 'draining', 'drained'):
        return False
    reason = re.sub(r'\s*\[[^\[\]]+@[^\[\]]+\]\s*$', '', reason).strip().lower()
    return bool(UPGRADE.fullmatch(re.sub(r'[- ]+', '_', reason)))


def belongs(gpu, user, split):
    # Never infer ownership from a reservation or from total device utilization
    # when unrelated clients share a device.
    real, active, _ = split(gpu)
    clients = [
        p
        for p in active
        if not p.get('job_id')
        and p.get('type') in ('C', 'C+G', 'M', 'M+C', 'M+C+G')
        and type(p.get('pid')) is int
        and p['pid'] > 0
        and p.get('proc') not in ('nvidia-cuda-mps-server', 'nvidia-cuda-mps-control', 'nvidia-smi')
    ]
    owned = [p for p in clients if p.get('user') == user]
    if not owned:
        return False
    if any(float(p.get('mem_mib', 0)) >= 2560 for p in owned):
        return True
    if real or len(owned) != len(gpu.get('legacy_pids', [])):
        return False
    return sum(float(p.get('mem_mib', 0)) for p in owned) >= 2560 or float(gpu.get('util_gpu', 0)) >= 5


def cards(sess, api, now=None):
    # Caller has already verified notice_state.owner. Never authorize a billing
    # alias, filter parameter, admin role, or matching UID on a different node.
    if not sess or not sess.get('is_personal') or not sess.get('csrf'):
        return ()
    now = time.time() if now is None else now
    owner = sess['primary_user']
    bindings = api['load_bindings']()['users']
    members = bindings.get(owner)
    if members is None:
        if owner != sess['login_user']:
            return ()
        members = {sess['login_node']: dict(user=owner, uid=sess['uid'])}
    elif members.get(sess['login_node']) != dict(
        user=sess['login_user'], uid=sess['uid'], gid=sess['gid']
    ):
        return ()
    candidates = []
    for node in api['NODES']:
        member = members.get(node)
        if not member:
            continue
        user, uid = member.get('user'), member.get('uid')
        if not user or type(uid) != int or not 1000 <= uid < 60000:
            continue
        if any(
            (node in rows and (rows[node].get('user') == user or rows[node].get('uid') == uid))
            for name, rows in bindings.items()
            if name != owner
        ):
            continue
        nd = api['read_node_state_json'](node) or {}
        users = nd.get('user_uids', {})
        if users.get(user) != uid or list(users.values()).count(uid) != 1:
            continue
        ts = float(nd.get('data_timestamp') or nd.get('timestamp') or 0)
        if (
            nd.get('node') != node
            or not nd.get('probe_ok')
            or not nd.get('apps_query_ok')
            or not math.isfinite(ts)
            or not -3 <= now - ts <= MAX_AGE
        ):
            continue
        if any(p.get('user') == user for g in nd.get('gpus', []) for p in g.get('legacy_pids', [])):
            candidates.append((node, user, uid))
    if not candidates:
        return ()
    # Reuse the dashboard snapshot with Slurm allocations and current drain flags.
    snap = api['collect_status']()
    if snap.get('queue_error'):
        return ()
    result = []
    for node, user, uid in candidates:
        info = snap.get('slurm_nodes', {}).get(node, {})
        state = info.get('state', '').strip().lower()
        if not state or state.startswith(('unk', 'down', 'fail', 'future', '?')):
            continue
        if exempt(state, info.get('reason') or ''):
            continue
        nd = snap['nodes'].get(node, {})
        if not nd.get('telemetry_healthy') or nd.get('user_uids', {}).get(user) != uid:
            continue
        if not -3 <= now - float(nd.get('data_timestamp') or nd.get('timestamp') or 0) <= MAX_AGE:
            continue
        indices = {
            g['index']
            for g in nd.get('gpus', [])
            if type(g.get('index')) is int
            and g['index'] >= 0
            and belongs(g, user, api['split_gpu_procs'])
        }
        if indices:
            result.append((node, sorted(indices)))
    return result
