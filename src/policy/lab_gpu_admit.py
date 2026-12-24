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
    if not leg or not g['slurm_pids'] or not window or window.get('empty'):
        return {}
    if not 0 <= now - window.get('poll', 0) <= 2 or not -1 <= now - window.get('stamp', 0) <= 3:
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


def healthy(window, now):
    """A valid empty poll is different from a lost or stale NVML sample."""
    return (
        isinstance(window, dict)
        and window.get('ok') is True
        and 0 <= now - window.get('poll', 0) <= 2
        and isinstance(window.get('seen'), dict)
        and (window.get('empty') is True or -1 <= now - window.get('stamp', 0) <= 3)
    )


def annotate(gpus, prev, types, servers):
    windows = snapshot()
    if not isinstance(windows, dict):
        windows = {}
    windows = {k: v for k, v in windows.items() if isinstance(v, dict)}
    by_uuid = {g['uuid']: g for g in (prev or {}).get('gpus', [])}
    now = time.time()
    for g in gpus:
        uuid = g['uuid']
        g.pop('legacy_status', None)
        g['legacy_proof'] = {}
        if not g.get('legacy_pids'):
            continue
        window = windows.get(uuid, {})
        try:
            if not healthy(window, now):
                g['legacy_status'] = 'unavailable'
                continue
            if any(window['seen'].get(str(p['pid']), 0) > 0 for p in g['legacy_pids']):
                g['legacy_status'] = 'active'
                continue
            g['legacy_proof'] = proof(
                g, by_uuid.get(uuid, {}), window, types, servers.get(uuid, ()), now
            )
        except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError):
            g['legacy_status'] = 'unavailable'
    apply_contexts(gpus, windows, now)
    for g in gpus:
        if g.get('legacy_pids') and not g.get('legacy_status'):
            g['legacy_status'] = 'unverified' if blocked(g, now) else 'quiet'


def blocked(g, now=None):
    """Only a current, process-bound proof may waive legacy protection."""
    try:
        legacy = g['legacy_pids']
        if not legacy:
            return False
        if g.get('legacy_status') in ('active', 'unavailable', 'unverified'):
            return True
        if (
            not all(0 < p['mem_mib'] < 2560 for p in legacy)
            or sum(p['mem_mib'] for p in legacy) >= 2560
        ):
            return True
        if not g['slurm_pids']:
            if not 0 <= g['util_gpu'] < 5:
                return True
            if not g.get('verified_idle_context'):
                return False
        proof = g.get('legacy_proof') or {}
        if not 0 <= (time.time() if now is None else now) - proof['at'] <= 30:
            return True
        if sorted((p['pid'], p['mem_mib']) for p in legacy) != [
            (pid, mem) for pid, _, mem in proof['ids']
        ]:
            return True
        if (
            g.get('verified_idle_context') is True
            and len(legacy) == 1
            and proof.get('waiver_uuid') == g['uuid']
            and proof.get('owner') == legacy[0]['user']
        ):
            return False
        return bool(g.get('verified_idle_context')) or not 300 <= proof['quiet']
    except (ValueError, TypeError, KeyError, OverflowError):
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


def apply_contexts(gpus, windows, now=None):
    now = time.time() if now is None else now
    for g in gpus:
        g.pop('verified_idle_context', None)
        g.get("legacy_proof", {}).pop("waiver_uuid", None)
    try:
        cfg = json.loads(LEASE.read_text())
    except (OSError, ValueError):
        return
    try:
        valid = eligible_contexts(cfg, gpus, windows, now)
    except (KeyError, ValueError, TypeError, IndexError, OSError, AttributeError):
        # Never authorize from an unreadable sample. A transient read error is
        # not sufficient evidence to permanently delete a live registration.
        return
    if not valid:
        LEASE.unlink(missing_ok=True)
        print("GPU context exception revoked", flush=True)
        return
    for g in gpus:
        uuid = g['uuid']
        legacy = g['legacy_pids']
        if uuid not in valid or len(legacy) != 1 or legacy[0]['pid'] != cfg['pid']:
            continue
        p = legacy[0]
        window = windows.get(uuid, {})
        if g.get('legacy_status') == 'unavailable' or not healthy(window, now):
            g['legacy_status'] = 'unavailable'
            continue
        if (
            g.get('legacy_status') == 'active'
            or p.get('type') not in ('C', 'C+G')
            or not 0 < p['mem_mib'] < 2560
        ):
            continue
        proof = g.get('legacy_proof') or {}
        ids = [[cfg['pid'], cfg['start'], p['mem_mib']]]
        if proof.get('ids') != ids:
            # No activity from a Slurm PID is normal during initialization
            # and CPU waits. Require an enrolled process, a successful empty
            # GPU-local query AND a fresh low device reading in this case.
            if window.get('empty') is not True or not 0 <= g.get('util_gpu', 100) < 5:
                g['legacy_status'] = 'unavailable'
                continue
            proof = dict(at=now, stable=now, ids=ids, quiet=0)
        proof.update(waiver_uuid=uuid, owner=p['user'])
        g.update(verified_idle_context=True, legacy_proof=proof, legacy_status='verified')
