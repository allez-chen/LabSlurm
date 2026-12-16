"""Bounded node-only GPU correlation. Never transmit PID, UUID, path or error text."""

import os, time, stat, json, re, subprocess
from pathlib import Path
from lab_failure import NODE, DATA, LABELS, store

CACHE = Path('/var/lib/lab-xid-events')


def pci_map():
    result = {}
    for p in Path('/proc/driver/nvidia/gpus').glob('*/information'):
        m = re.search(r'GPU UUID:\s*(GPU-[a-f0-9-]+)', p.read_text())
        if m:
            result[p.parent.name.lower().split('.')[0]] = m[1]
    return result


def update(snap, data, events, pcis, now):
    stamp = int(data.get('data_timestamp', 0))
    hist = snap.get('hist', [])
    if data.get('probe_ok') and data.get('apps_query_ok') and 0 <= now - stamp <= 30:
        jobs = {}
        for g in data['gpus']:
            clients = [
                [int(p['pid']), str(p['job_id']), 'M' in p['type'].split('+')]
                for p in g.get('slurm_pids', [])
                if str(p.get('job_id', '')).isdigit() and int(p['pid']) > 0
            ]
            if clients:
                jobs[g['uuid']] = clients
        if not hist or hist[-1][0] < stamp:
            hist.append([stamp, jobs])
    saved = {tuple(row) for row in snap.get('events', []) if now - row[1] < 8 * 86400}
    for row in events:
        m = re.search(r'NVRM: Xid \(PCI:([a-fA-F0-9:]+)\): (\d{1,4})\b', row.get('MESSAGE', ''))
        if not m:
            continue
        t = int(row['__REALTIME_TIMESTAMP']) // 1000000
        uuid = pcis.get(m[1].lower())
        pid = re.search(r'\bpid=(\d+)', row['MESSAGE'])
        frames = [(ts, slots) for ts, slots in hist if 0 <= t - ts <= 30]
        if not uuid or not frames:
            continue
        clients = frames[-1][1].get(uuid, [])
        for p, j, mps in clients:
            match = pid and p == int(pid[1])
            if not match and not mps:
                continue
            saved.add((j, t, ('xid_pid:' if match else 'xid_peer:') + m[2]))
    return dict(hist=hist[-6:], events=sorted(saved, key=lambda r: r[1])[-256:])


def acl_proofs():
    """Private authenticated controller telemetry. No paths or user payloads."""
    root = Path('/run/lab-acl-attested')
    if not root.is_dir() or root.is_symlink() or root.stat().st_uid or root.stat().st_mode & 0o077:
        return []
    rows = []
    now = time.time()
    for p in root.glob('*.json'):
        try:
            if p.is_symlink() or p.stat().st_uid or p.stat().st_size > 180:
                continue
            j, t, kind = json.loads(p.read_text())
            if now - t > 8 * 86400:
                if os.geteuid() == 0:
                    p.unlink()
                continue
            if (
                str(j) == p.stem
                and type(t) == int
                and isinstance(kind, str)
                and kind.startswith('aclproof:')
            ):
                rows.append([j, t, kind])
        except (OSError, ValueError, TypeError):
            pass
    return rows[-512:]


def launch_sample(now):
    from lab_launch_trace import STAGES, ERRORS

    result = []
    for p in DATA.glob('*.stage'):
        try:
            if not re.fullmatch(r'[1-9][0-9]{0,8}', p.stem):
                continue
            fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > 96:
                    continue
                j, t, s, e = json.loads(os.read(fd, 97))
            finally:
                os.close(fd)
            if (
                j == p.stem
                and type(t) == int
                and -5 <= now - t <= 8 * 86400
                and s in STAGES
                and e in ERRORS
            ):
                result.append([j, t, 'launch:' + s + ':' + e])
        except (OSError, TypeError, ValueError):
            continue
    return sorted(result, key=lambda row: row[1])[-1500:]


def sample(node):
    if node != NODE:
        return []
    now = int(time.time())
    out = []
    if DATA.is_dir():
        for path in DATA.glob('*.json'):
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_size > 192:
                        continue
                    j, start, end, code = json.loads(os.read(fd, 193))
                finally:
                    os.close(fd)
                if (
                    re.fullmatch('[1-9][0-9]{0,8}', j)
                    and code in LABELS
                    and type(start) == type(end) == int
                    and 0 < start <= end
                    and -5 <= now - end <= 8 * 86400
                ):
                    out.append([j, end, 'diag:' + str(start) + ':' + code])
            except (OSError, TypeError, ValueError):
                continue
    try:
        CACHE.mkdir(mode=0o700, exist_ok=True)
        f = CACHE / 'events.json'
        prev = json.loads(f.read_text()) if f.exists() else {}
        d = json.loads((Path('/run/lab-gpu-state') / (node + '.json')).read_text())
        query = subprocess.run(
            [
                '/usr/bin/journalctl',
                '-k',
                '--since=@' + str(now - 75),
                '-q',
                '-o',
                'json',
                '--output-fields=MESSAGE',
                '--no-pager',
                '-g',
                'NVRM: Xid',
            ],
            text=True,
            timeout=1,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        # journalctl --grep returns 1 when no line matches. Still retain
        # pre-fault GPU samples in otherwise quiet windows.
        rows = query.stdout
        if query.returncode not in (0, 1) or (query.returncode == 1 and query.stderr.strip()):
            print('Xid journal unavailable', query.returncode, flush=True)
        state = update(prev, d, [json.loads(l) for l in rows.splitlines() if l], pci_map(), now)
        store(f, state)
        out.extend(state['events'])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print('Xid collection unavailable', type(exc).__name__, flush=True)
    try:
        launch = launch_sample(now)
    except Exception:
        launch = []
    return out[-2000:] + acl_proofs() + launch
