"""Additional checks for mixing a Slurm allocation with small, quiet CUDA contexts."""

import json, os, time
from pathlib import Path


def snapshot():
    try:
        return json.loads(Path('/run/lab-gpu-activity/window').read_text())
    except (ValueError, OSError):
        return {}


def proof(g, old, window, types, servers, now):
    leg = g['legacy_pids']
    if not leg or not g['slurm_pids'] or not window:
        return {}
    if not 0 <= now - window['poll'] <= 2 or not -1 <= now - window['stamp'] <= 3:
        return {}
    if sum(float(p['mem_mib']) for p in leg) >= 2560:
        return {}
    ids = []
    for p in leg:
        pid = int(p['pid'])
        if (
            types.get((g['index'], pid)) not in ('C', 'C+G')
            or p.get('user', '?') == '?'
            or not 0 < p['mem_mib'] < 2560
        ):
            return {}
        start = int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19])
        if time.clock_gettime(time.CLOCK_BOOTTIME) - start / os.sysconf('SC_CLK_TCK') < 300:
            return {}
        ids.append([pid, start, p['mem_mib']])
    seen = window['seen']
    sources = {str(p['pid']) for p in g['slurm_pids'] if p['job_id'] and 'M' not in p['type']}
    if any('M' in p['type'] for p in g['slurm_pids']):
        sources.update(str(pid) for pid in servers)
    if not any(-1 <= now - seen.get(pid, 0) <= 3 for pid in sources):
        return {}
    ids.sort()
    prev = old.get('legacy_proof', {})
    last = prev.get('at', 0)
    began = prev.get('stable', now) if 0 < now - last < 35 and ids == prev.get('ids') else now
    since = max(began, window['since'], max(seen.get(str(pid), 0) for pid, _, _ in ids))
    return dict(at=now, stable=began, ids=ids, quiet=int(max(0, window['stamp'] - since)))


def annotate(gpus, prev, types, servers):
    try:
        windows = snapshot()
        by_uuid = {g['uuid']: g for g in (prev or {}).get('gpus', [])}
        for g in gpus:
            uuid = g['uuid']
            g['legacy_proof'] = proof(
                g,
                by_uuid.get(uuid, {}),
                windows.get(uuid, {}),
                types,
                servers.get(uuid, ()),
                time.time(),
            )
        apply_contexts(gpus, windows)
    except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError):
        for g in gpus:
            g.pop('legacy_proof', None)


def blocked(g, now=None):
    legacy = g['legacy_pids']
    if not legacy:
        return False
    if sum(float(p['mem_mib']) for p in legacy) >= 2560:
        return True
    # On a card without Slurm tasks, retain the existing storage/legacy guard policy.
    if not g['slurm_pids']:
        return g['util_gpu'] >= 5
    proof = g.get('legacy_proof') or {}
    try:
        return not (
            0 <= (time.time() if now is None else now) - proof['at'] <= 30
            and (
                proof['quiet'] >= 300
                or (proof.get('waiver_uuid') and proof['waiver_uuid'] == g['uuid'] and len(legacy) == 1)
            )
            and sorted((p['pid'], p['mem_mib']) for p in legacy)
            == [(pid, mem) for pid, _, mem in proof['ids']]
        )
    except (ValueError, TypeError, KeyError):
        return True


# A one-time exception for a verified process incarnation. No automatic enrollment.
LEASE = Path('/run/lab-known-context/lease.json')


def eligible_contexts(cfg, gpus, windows, now):
    pid = cfg['pid']
    proc = Path('/proc') / str(pid)
    stat = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    if (
        stat[0] in ('X', 'Z')
        or int(stat[19]) != cfg['start']
        or proc.stat().st_uid != cfg['uid']
        or Path('/proc/sys/kernel/random/boot_id').read_text().strip() != cfg['boot']
        or 'slurm' in (proc / 'cgroup').read_text()
    ):
        return set()
    valid = set()
    for g in gpus:
        uuid = g['uuid']
        w = windows.get(uuid, {})
        if w.get('seen', {}).get(str(pid), 0) > 0:
            return set()
        entries = [p for p in g['legacy_pids'] if p['pid'] == pid]
        if not entries:
            continue
        if len(entries) != 1 or uuid not in cfg['mem']:
            return set()
        p = entries[0]
        if p['user'] != cfg['user'] or not 0 < p['mem_mib'] <= cfg['mem'][uuid]:
            return set()
        valid.add(uuid)
    return valid


def apply_contexts(gpus, windows):
    for g in gpus:
        g.pop('verified_idle_context', None)
        g.get("legacy_proof", {}).pop("waiver_uuid", None)
    try:
        cfg = json.loads(LEASE.read_text())
    except (OSError, ValueError):
        return
    try:
        valid = eligible_contexts(cfg, gpus, windows, time.time())
    except (KeyError, ValueError, TypeError, IndexError, OSError):
        valid = set()
    if not valid:
        LEASE.unlink(missing_ok=True)
        print("GPU context exception revoked", flush=True)
        return
    for g in gpus:
        proof = g.get('legacy_proof', {})
        # An enrolled process can outlive the last Slurm job. Require the same
        # verified PID incarnation, owner, GPU and memory ceiling on every probe.
        if (g['uuid'] in valid and len(g['legacy_pids']) == 1
                and g['legacy_pids'][0]['pid'] == cfg['pid']):
            g['verified_idle_context'] = True
        if (
            g['uuid'] in valid
            and len(proof.get('ids', [])) == 1
            and proof['ids'][0][:2] == [cfg['pid'], cfg['start']]
        ):
            proof['waiver_uuid'] = g['uuid']
