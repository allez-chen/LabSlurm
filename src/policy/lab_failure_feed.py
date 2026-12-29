"""Bounded node-only GPU correlation. Never transmit PID, UUID, path or error text."""

import os, time, stat, json, re, subprocess
from pathlib import Path
from lab_failure import NODE, DATA, PREVIOUS, LABELS, store
from lab_xid import tag

CACHE = Path('/var/lib/lab-xid-events')


def pci_map():
    result = {}
    for p in Path('/proc/driver/nvidia/gpus').glob('*/information'):
        m = re.search(r'GPU UUID:\s*(GPU-[a-f0-9-]+)', p.read_text())
        if m:
            result[p.parent.name.lower().split('.')[0]] = m[1]
    return result


# A fault is a card-level observation, never an attribution of user blame.
FAULT = re.compile(r'NVRM: Xid \(PCI:([a-fA-F0-9:]+)(?:\.\d+)?\): (\d{1,4})\b')
FATAL = {13, 31, 43, 48, 61, 62, 64, 74, 79, 94, 95, 109, 119, 120}
MPS_LINE = re.compile(
    r'^\[([0-9-]+ [0-9:]+)\.\d+ Server (\d+)\] Client \{PID: (\d+), Context(?: ID)?: \d+\} '
    r'(encountered a fatal GPU error\.|on device \d+ to be torn down)$'
)


def teardown(lines, when, pid, required_server=None):
    """Pair only a kernel-matched fatal client and its own server's teardown."""
    server = None
    result = {}
    for line in lines:
        m = MPS_LINE.match(line)
        if not m or (required_server is not None and int(m[2]) != required_server):
            continue
        try:
            ts = time.mktime(time.strptime(m[1], '%Y-%m-%d %H:%M:%S'))
        except (ValueError, OverflowError):
            continue
        if abs(ts - when) > 2:
            continue
        client = int(m[3])
        if m[4].startswith('encountered'):
            server = m[2] if client == pid else None
            if server:
                result[pid] = 'fatal'
        elif server == m[2] and client != pid:
            result[client] = 'impact'
    return result


def mps_tail(uuid):
    import pwd

    if not re.fullmatch('GPU-[a-fA-F0-9-]{36}', uuid):
        return []
    try:
        uid = pwd.getpwnam('_labmps').pw_uid
        directory = '/tmp/mps-shared-log-' + uuid[4:16]
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        parent = os.open(directory, flags | os.O_DIRECTORY)
        try:
            if os.fstat(parent).st_uid != uid:
                return []
            fd = os.open('server.log', flags, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(fd)
            if st.st_uid != uid or not stat.S_ISREG(st.st_mode):
                return []
            f.seek(max(0, st.st_size - 65536))
            return f.read(65536).decode(errors='replace').splitlines()
    except (OSError, KeyError):
        return []


def mps_ready(uuid):
    if not re.fullmatch('GPU-[a-fA-F0-9-]{36}', uuid):
        return False
    try:
        result = subprocess.run(
            ['/usr/bin/setpriv', '--reuid=_labmps', '--regid=_labmps', '--clear-groups',
             '/usr/bin/nvidia-cuda-mps-control'],
            env={'CUDA_MPS_PIPE_DIRECTORY': '/tmp/mps-shared-' + uuid[4:16], 'PATH': '/usr/bin:/bin'},
            input='get_server_list\n', stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=0.5,
        )
        return result.returncode == 0 and all(p.isdigit() for p in result.stdout.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def recovered():
    """One bounded read for all affected GPUs. Never create a CUDA context."""
    try:
        rows = subprocess.check_output(
            ['/usr/bin/nvidia-smi', '--query-gpu=uuid,gpu_recovery_action,temperature.gpu,'
             'ecc.errors.uncorrected.volatile.total', '--format=csv,noheader,nounits'],
            text=True, timeout=2, stderr=subprocess.DEVNULL,
        )
        fields = ([v.strip() for v in line.split(',')] for line in rows.splitlines())
        return {u for u, action, temp, ecc in fields if action == 'None' and temp.isdigit()
                and int(temp) < 90 and ecc in ('0', '[N/A]', 'N/A')}
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()


def health(previous, data, events, pcis, now, journal_ok):
    # Keep the last event even after recovery so overlapping journal reads
    # cannot re-arm the hold. A repeated or stale probe never advances it.
    state = {u: dict(v) for u, v in previous.items()}
    for row in events:
        m = FAULT.search(row.get('MESSAGE', ''))
        if not m or int(m[2]) not in FATAL:
            continue
        u = pcis.get(m[1].lower())
        t = int(row['__REALTIME_TIMESTAMP'])
        if u and t > state.get(u, {}).get('fault', 0):
            state[u] = dict(fault=t, count=0, last=0)
    pending = {u for u, v in state.items() if v['count'] < 3}
    stamp = int(data.get('data_timestamp', 0))
    valid = (journal_ok and data.get('probe_ok') and data.get('apps_query_ok')
             and 0 <= now - stamp <= 30)
    good = recovered() if pending and valid else set()
    cards = {g['uuid']: g for g in data.get('gpus', [])}
    for u in pending:
        v = state[u]
        g = cards.get(u, {})
        if (u not in good or not g.get('compute_default') or not mps_ready(u) or not g.get('mem_total_mib')
                or not isinstance(g.get('mem_free_mib'), int) or stamp <= v['fault'] / 1e6):
            v.update(count=0, last=0)
        elif stamp > v['last']:
            count = v['count'] if stamp - v['last'] <= 45 else 0
            if stamp - v['last'] >= 10:
                v.update(count=min(2 if stamp - v['fault'] / 1e6 < 60 else 3, count + 1), last=stamp)
    return state


def exit_peers(uuid, micros, pid, lines, root=Path('/run/lab-mps-exit')):
    """Require root evidence and independent kernel, MPS and sampler identity."""
    peers = set()
    for path in root.glob('*.json'):
        try:
            ns = int(path.name.split('-')[0])
            if not 0 <= micros * 1000 - ns <= 2_000_000_000:
                continue
            st = path.lstat()
            if st.st_uid or not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
                continue
            r = json.loads(path.read_text())
            if r['uuid'] != uuid or r['at'] != ns or r['outcome'] not in ('begin','ack','unconfirmed'):
                continue
            roles = teardown(lines, micros // 1000000, pid, int(r['server']))
            if pid != r['pid'] and not any(p == pid and j != r['job'] for p,j in r['peers']):
                continue
            peers.update((p,j) for p,j in r['peers'] if p in roles and j != r['job'])
        except (OSError, KeyError, ValueError, TypeError):
            continue
    return peers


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
    links = {tuple(row) for row in snap.get('links', []) if now - row[1] < 8 * 86400}
    for row in events:
        m = FAULT.search(row.get('MESSAGE', ''))
        if not m:
            continue
        t = int(row['__REALTIME_TIMESTAMP']) // 1000000
        uuid = pcis.get(m[1].lower())
        pid = re.search(r'\bpid=(\d+)', row['MESSAGE'])
        frames = [(ts, slots) for ts, slots in hist if 0 <= t - ts <= 30]
        if not uuid or not frames:
            continue
        clients = frames[-1][1].get(uuid, [])
        if pid and not any(p == int(pid[1]) for p, _, _ in clients):
            # A probe taken in the fault second may already have lost all clients.
            before = [slots.get(uuid, []) for ts, slots in frames if ts < t]
            if before and any(p == int(pid[1]) for p, _, _ in before[-1]):
                clients = before[-1]
        # Never infer that an unrelated MPS process sharing a mixed GPU
        # was torn down solely because a non-MPS PID encountered a fault.
        roles = {}
        affected = set()
        if pid and any(mps and p == int(pid[1]) for p, _, mps in clients):
            lines = mps_tail(uuid)
            roles = teardown(lines, t, int(pid[1]))
            if roles and m[2] == '31':
                affected = exit_peers(uuid, int(row['__REALTIME_TIMESTAMP']), int(pid[1]), lines)
        for p, j, mps in clients:
            if m[2] == '31' and pid:
                role = roles.get(p) if mps else None
                if not role:
                    role = 'pid' if p == int(pid[1]) else ('peer' if mps else None)
                if role:
                    links.add((j, t, tag(uuid, row['__REALTIME_TIMESTAMP'], role)))
            if mps and p in roles:
                if (p,j) in affected:
                    saved.add((j, t, 'mps_exit:31'))
                saved.add((j, t, 'xid_' + roles[p] + ':' + m[2]))
                continue
            match = pid and p == int(pid[1])
            if not match and not mps:
                continue
            saved.add((j, t, ('xid_pid:' if match else 'xid_peer:') + m[2]))
    return dict(hist=hist[-6:], events=sorted(saved, key=lambda r: r[1])[-256:],
                links=sorted(links, key=lambda r: r[1])[-256:])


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
    for p in (f for d in (DATA, PREVIOUS) for f in d.glob('*.stage')):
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


def sample(node, report=None):
    if node != NODE:
        return []
    now = int(time.time())
    out = []
    for folder in (DATA, PREVIOUS):
        for path in folder.glob('*.json'):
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
        events = [json.loads(l) for l in rows.splitlines() if l]
        pcis = pci_map()
        state = update(prev, d, events, pcis, now)
        ok = query.returncode == 0 or (query.returncode == 1 and not query.stderr.strip())
        state['health'] = health(prev.get('health', {}), d, events, pcis, now, ok)
        if report is not None:
            report['_gpu_holds'] = sorted(u for u, v in state['health'].items() if v['count'] < 3)
        store(f, state)
        out.extend(state['events'])
        out.extend(state['links'])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print('Xid collection unavailable', type(exc).__name__, flush=True)
    try:
        launch = launch_sample(now)
    except Exception:
        launch = []
    return out[-2000:] + acl_proofs() + launch
