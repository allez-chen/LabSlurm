"""One- or two-shard loans. Only Slurm's privileged AdminComment authorizes a loan."""
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import time

BIN = '/opt/lab-slurm/25.11.9/bin/'
ENABLE = Path('/etc/slurm/lab-vram-loans.since')
MAX_SHARDS = Path('/etc/slurm/lab-vram-loans.max-shards')
TAG = re.compile(
    r'lv[12]:([1-9]\d{0,8}):(\d{10}):([A-Za-z0-9_.-]{1,71}):(\d{1,2}):(\d{1,2}):(\d{1,10}):(\d{10})'
)
COOLDOWN = 60
EXPIRED = re.compile(r'lv-expired:([1-9][0-9]{0,8}):([0-9]{10}):([0-9]{10})')
BOOST = -20000
HARD_FREE = 100 * 1024**2
PEAK_MAX_AGE = 60
PEAK_FILE = Path('/run/lab-vram-peaks/peak.json')


def run(*args):
    return subprocess.check_output(
        [BIN + args[0], *args[1:]], text=True, timeout=3, stderr=subprocess.PIPE
    )


def tokens():
    # Fixed offsets; never search a user-controlled job name or command line.
    text = run(
        'squeue',
        '-ha',
        '-t',
        'all',
        '-O',
        'JobID:14,StateCompact:8,RestartCnt:8,tres-per-node:36,admin_comment:165',
    )
    result = {}
    for line in text.splitlines():
        j, st, restart, tag = (
            line[:14].strip(),
            line[14:22].strip(),
            line[22:30].strip(),
            line[66:].strip(),
        )
        if j.isdigit() and restart.isdigit():
            loan = parse(j, tag)
            if loan and line[30:66].strip() != 'gres/shard:' + str(loan['physical']):
                tag = 'invalid-allocation'
            result[j] = (st, int(restart), tag)
    return result


def parse(j, tag):
    m = TAG.fullmatch(tag)
    if not m or m[1] != j or int(m[4]) >= 32:
        return None
    borrowed, width = int(tag[2]), int(m[5])
    if borrowed < width <= 48:
        return dict(
            submit=int(m[2]),
            node=m[3],
            slot=int(m[4]),
            width=width,
            borrowed=borrowed,
            physical=width - borrowed,
            until=int(m[7]),
        )


def loan_ready(j, submitted, marker, now):
    """An expired marker permits re-evaluation only. It never grants a loan."""
    if marker in ('', '(null)', 'lv-expired'):
        # Pre-0.8.2 expiries carry no timestamp. Do not bulk edit the queue.
        return True
    m = EXPIRED.fullmatch(marker)
    return bool(m and m[1] == j and int(m[2]) == submitted
                and 0 < submitted < int(m[3]) <= now)


def live_limit():
    # Protect mixed-version rollouts. Existing grants are always decoded by tag.
    try:
        return 2 if MAX_SHARDS.read_text().strip() == '2' else 1
    except (OSError, UnicodeError):
        return 1


def update(j, *spec):
    return run('scontrol', 'update', 'JobId=' + j, *spec)


def peak_book(frames, now, prior):
    # Keep high water marks after the last client exits, through the retry window.
    book = {j: list(v) for j, v in prior.items() if 0 <= now - v[1] <= 600}
    for ts, cards in frames:
        if not 0 <= now - ts <= 90:
            continue
        totals = {}
        for _, _, jobs in cards.values():
            for j, (mib, _) in jobs.items():
                if j.isdigit() and type(mib) is int and mib > 0:
                    totals[j] = totals.get(j, 0) + mib
        for j, value in totals.items():
            first, last, peak = book.get(j, (ts, ts, 0))
            book[j] = [min(first, ts), max(last, ts), max(peak, value)]
    return book


def remember(frames):
    import fcntl
    import tempfile

    directory = PEAK_FILE.parent
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        dest = PEAK_FILE
        prior = json.loads(dest.read_text()) if dest.exists() else {}
        book = peak_book(frames, int(time.time()), prior)
        with tempfile.NamedTemporaryFile(mode='w', dir=directory, delete=False) as out:
            json.dump(book, out)
        os.replace(out.name, dest)
        return book


def valid_peak(record):
    return (isinstance(record, (tuple, list)) and len(record) == 3
            and all(type(x) is int and x > 0 for x in record)
            and record[0] <= record[1])


def guard_peaks(frames, now):
    """Merge recent and immediate samples in memory. The guard has a read-only /run."""
    try:
        prior = json.loads(PEAK_FILE.read_bytes())
    except (OSError, ValueError):
        return {}
    if not isinstance(prior, dict):
        return {}
    # A short sample cannot replace lost history or refresh a stale ledger.
    # The writer publishes complete snapshots by atomic rename.
    known = {j: v for j, v in prior.items()
             if valid_peak(v) and 0 <= now - v[1] <= PEAK_MAX_AGE}
    merged = peak_book(frames, now, known)
    return {j: merged[j] for j in known}


def measured_peak(j, grant, peaks, *, at=None, started=None):
    """A missing, stale or recycled measurement is not proof of a below-limit run."""
    record = peaks.get(j) if isinstance(peaks, dict) else None
    if not valid_peak(record):
        return None
    first, last, peak = record
    if first < max(grant['submit'], started or 0) - 3:
        return None
    # Match the final minute of the run, not the time a delayed diagnostic arrived.
    if at is not None and not -3 <= at - last <= PEAK_MAX_AGE:
        return None
    return peak


def over_budget(j, grant, peaks, **window):
    # Use the original shard budget, not the reduced physical allocation.
    peak = measured_peak(j, grant, peaks, **window)
    return None if peak is None else peak > grant['width'] * 4096


def restore_partitions(pending, j, tag, loan):
    """Only restore targets proven by the original signed dispatch plan."""
    rows = pending.query(j)
    if len(rows) != 1:
        return []
    row = dict(rows[0], reason='Resources', width=loan['width'], edit_marker=tag)
    item = pending.read_plan(row, pending.KEY.read_bytes().strip())
    if (not item or item['whole'] or not item['mps'] or item.get('gpus', 1) != 1
            or set(item['widths'].values()) != {loan['width']}
            or not all(n in pending.plan.PART for n in item['widths'])):
        return []
    return ['Partition=' + ','.join(pending.plan.PART[n] for n in item['widths'])]


def recover(j, st, restarts, tag, loan, now, events, packet=None, pending=None):
    """Reconcile after failover. Never restart a running job from a diagnostic."""
    width = loan['width']
    parts = []
    if pending is not None and st == 'PD' and (restarts == 1 or now > loan['until']):
        parts = restore_partitions(pending, j, tag, loan)
    if st == 'PD' and not restarts and now > loan['until']:
        # Gracefully undo any offer that did not actually start.
        if tokens().get(j) == (st, restarts, tag):
            marker = f"lv-expired:{j}:{loan['submit']}:{int(now) + COOLDOWN}"
            update(j, *parts, 'Gres=shard:' + str(width), 'AdminComment=' + marker)
            return True
        return
    if st == 'PD' and restarts == 1:
        if tokens().get(j) != (st, restarts, tag):
            return
        update(j, *parts, 'Gres=shard:' + str(width), 'Nice=' + str(BOOST), 'AdminComment=lv-retry:' + j)
        run('scontrol', 'release', j)
        logging.warning('VRAM loan retry restored JobId=%s shards=%d', j, width)
        return
    if st != 'F' or restarts:
        return
    # A host OOM, nonzero exit, Xid, cancellation or stale notice is insufficient.
    for jid, end, code in events:
        match = re.fullmatch(r'diag:(\d+):gpu_oom', code)
        if (
            str(jid) != j
            or not match
            or not 0 <= now - end < 240
            or not loan['submit'] <= int(match[1]) <= loan['until'] + 120
        ):
            continue
        if not packet or packet.get('ts', 0) < end:
            return
        peaks = packet.get('items', {}).get('_vram_peaks', {})
        if over_budget(j, loan, peaks, at=end, started=int(match[1])) is not False:
            return
        if tokens().get(j) == (st, restarts, tag):
            run('scontrol', 'requeuehold', j)
            logging.warning('VRAM loan GPU OOM JobId=%s requeued once', j)
        return


def warmup(row):
    return 900 if row.get('complete_runs', 0) >= 2 else 1800


def stable(row, now):
    # Do not count pre-observation runtime, stale samples or long gaps.
    return (
        0 <= now - row.get('last', 0) <= 45
        and row['last'] - max(row.get('start', now), row.get('observed_since', now)) >= warmup(row)
        and '300' in row.get('growth_mib_h', {})
    )


def required_shards(row):
    """Return zero if this proposal cannot keep at least one physical shard."""
    used, request = row['reserved'], row['request']
    if used <= 0 or request <= 0 or used % 4096 or request % 4096:
        return 0
    capacity = row.get('slots', round(row['capacity'] / 4096))
    available = capacity - used // 4096
    return request // 4096 - available if 0 < available < request // 4096 else 0


def eligible(row, req, live, report, status, since, now, *, limit=1):
    j = req['id']
    if (
        row['reasons']
        or (row['node'] in req.get('reuse_only', {})
            and row.get('slot') not in req['reuse_only'][row['node']])
        or not req.get('mps')
        or req['width'] < 2
        or not 0 < since <= now
        or not 0 < req['start'] <= now - 60
        or not req['priority']
        or row['request'] != req['width'] * 4096
        or not 1 <= required_shards(row) <= limit <= 2
        or row['worst_free'] < 4096
        or row['samples'] < 300
    ):
        return False
    v = live.get(j, {})
    if (
        not v.get('auto')
        or (v.get('vram', 0) + 3) // 4 != req['width']
        or status.get(j, ())[:2] != ('PD', 0)
        or not loan_ready(j, req['start'], status[j][2], now)
    ):
        return False
    for peer in row['members']:
        resident = report['active'].get(peer, {})
        p = live.get(peer, {})
        if (
            status.get(peer, ())[:2] != ('R', 0)
            or not loan_ready(peer, p.get('submitted'), status[peer][2], now)
            or not 0 < p.get('submitted', 0) <= p.get('start', 0)
            or p.get('st') != 'R'
            or p.get('start') != resident.get('start')
            or not stable(resident, now)
            or p.get('node') != row['node']
            or not p.get('mps')
            or resident.get('oom')
            or resident.get('rising')
            or resident.get('evidence') not in ('historical', 'limited')
            or resident.get('clients') != 1
            or '300' not in resident.get('growth_mib_h', {})
        ):
            return False
    return bool(row['members'])


def offer_key(j, submitted, node, slot, width, signature):
    return f'{j}:{submitted}:{node}:{slot}:{width}:{signature}'


def defer_repeat(book, j, loan, tag, now):
    """Back off repeated expiries only on the same card and resident set."""
    signature = TAG.fullmatch(tag)[6]
    key = offer_key(j, loan['submit'], loan['node'], loan['slot'], loan['width'], signature)
    old = book.get(key, {})
    if old.get('expiry') == loan['until']:
        return
    failures = min(4, old.get('failures', 0) + 1) if 0 <= now-old.get('at', 0) <= 1800 else 1
    book[key] = dict(failures=failures, expiry=loan['until'], at=now,
                     after=now + min(300, COOLDOWN * 2**(failures-1)))


def dispatch(now, pending, live, report, ram, queue, replay, *, backoff=None):
    import lab_auto
    import socket

    host = pending.ENDPOINTS.get(socket.gethostname().split('.')[0])
    if (
        not host
        or not pending.lab_drain._leader(host)
        or any(Path(p).exists() for p in ('/etc/slurm/uid-window.json', '/run/lab-upgrade-freeze'))
    ):
        return
    status = tokens()
    if backoff is None:
        backoff = {}
    for key, record in list(backoff.items()):
        if (not isinstance(record, dict) or not all(type(record.get(k)) == int
                for k in ('failures','expiry','at','after')) or not 0 <= now-record['at'] <= 1800
                or not 0 <= record['after']-record['at'] <= 300):
            backoff.pop(key)
    for j, (st, restarts, tag) in status.items():
        # A controller may have stopped between restoring the GRES and release.
        if st == 'PD' and restarts == 1 and tag == 'lv-retry:' + j:
            fresh = pending.query(j)
            if (
                fresh
                and not fresh[0]['priority']
                and 'job_requeued_in_held_state'
                in run('scontrol', 'show', 'job', j).replace(' ', '_')
            ):
                run('scontrol', 'release', j)
            continue
        loan = parse(j, tag)
        if not loan:
            continue
        events = ram.get(loan['node'], {}).get('items', {}).get('_job_events', [])
        if st == 'PD' and not restarts and now > loan['until']:
            import lab_edit
            try:
                with lab_edit.lock(j):
                    fresh = pending.query(j)
                    if (len(fresh) != 1 or fresh[0]['start'] != loan['submit']
                            or fresh[0]['nodes'] != [loan['node']]
                            or fresh[0]['width'] != loan['physical']):
                        continue
                    if recover(j, st, restarts, tag, loan, now, events, ram.get(loan['node']), pending):
                        defer_repeat(backoff, j, loan, tag, int(now))
            except BlockingIOError:
                continue
        else:
            recover(j, st, restarts, tag, loan, now, events, ram.get(loan['node']), pending)
    if not ENABLE.is_file() or not replay['rows']:
        return
    since = int(ENABLE.read_text().strip())
    if since <= 0 or since > now or replay['reserve_mib'] != 4096:
        return
    limit = live_limit()
    jobs = {q['id']: q for q in queue}
    key = pending.KEY.read_bytes().strip()
    # At most one modification per poll. Slurm rechecks the live device,
    # membership, retry reservations, other waiters and all ordinary limits.
    for row in sorted(
        replay['rows'], key=lambda r: (pending.queue_order(jobs[r['pending']]), -r['worst_free'])
    ):
        req = jobs[row['pending']]
        if not eligible(row, req, live, report, status, since, now, limit=limit):
            continue
        n, j = row['node'], req['id']
        key_id = offer_key(j, req['start'], n, row['slot'], req['width'], lab_auto.signature(row['members']))
        if backoff.get(key_id, {}).get('after', 0) > now:
            continue
        if req['reason'] not in pending.RESOURCE_REASONS:
            continue
        # Reject unavailable layouts before reading signed plans or issuing
        # per-job RPCs. Many legacy expiries can become eligible at once.
        borrowed = required_shards(row)
        physical = req['width'] - borrowed
        if (physical < 1 or not 0 <= time.time() - now <= 10
                or pending.plan.read_fit(n, physical, 4, True, now, index=row['slot']) <= 0):
            continue
        req = dict(req, loan_marker=status[j][2])
        item = pending.loan_plan(req, key)
        if (
            not item
            or (item.get('static_mac') and len(req['nodes']) > 1)
            or item['whole']
            or not item['mps']
            or item['unit'] != 4
            or set(item['widths'].values()) != {req['width']}
            or any(req['width'] * 4 >= pending.plan.HARDWARE[h][0] for h in item['widths'])
            or (item['prefer'] and now < req['start'] + item['wait'])
            or any(pending.plan.read_fit(h, req['width'], 4, True, now,
                                         allowed_indices=req.get('reuse_only', {}).get(h)) > 0
                   for h in req['nodes'])
        ):
            continue
        # Only signed, unmodified batch jobs with no existing recovery credit.
        detail = run('scontrol', 'show', 'job', j)
        if (
            'Extra=lab-recovery-' in detail
            or 'Requeue=1 Restarts=0' not in detail
            or 'Nice=0 ' not in detail
            or tokens().get(j) != status[j]
        ):
            continue
        if not 0 <= time.time() - now <= 10:
            break
        tag = 'lv{}:{}:{}:{}:{}:{}:{}:{}'.format(
            borrowed,
            j,
            req['start'],
            n,
            row['slot'],
            req['width'],
            lab_auto.signature(row['members']),
            now + 20,
        )
        result = pending.amend(
            req,
            [
                'Partition=' + pending.plan.PART[n],
                'Gres=shard:' + str(physical),
                'AdminComment=' + tag,
            ],
            key,
            item,
            retries=0,
        )
        logging.warning('VRAM loan offer %s %s', tag, result)
        break


def control(uuid, command):
    """Only the MPS service identity talks to its per-GPU control socket."""
    if not re.fullmatch(r'GPU-[0-9a-fA-F-]{36}', uuid):
        raise ValueError('invalid device')
    return subprocess.check_output(
        [
            '/usr/bin/setpriv',
            '--reuid=_labmps',
            '--regid=_labmps',
            '--clear-groups',
            '/usr/bin/nvidia-cuda-mps-control',
        ],
        timeout=1,
        text=True,
        input=command + '\n',
        stderr=subprocess.PIPE,
        env={'CUDA_MPS_PIPE_DIRECTORY': '/tmp/mps-shared-' + uuid[4:16], 'PATH': '/usr/bin:/bin'},
    ).split()


def _borrower_rank(item, peaks):
    _, _, j, loan = item
    peak_mib = measured_peak(j, loan, peaks) or 0
    over = peak_mib > loan['width'] * 4096
    return (over, loan['borrowed'], peak_mib, loan['submit'], int(j))


def protect(
    node,
    uuid,
    free_bytes,
    client_job,
    snapshot=tokens,
    ctl=control,
    rpc=run,
    measure=None,
    *,
    slot=None,
):
    if free_bytes() > HARD_FREE:
        return
    candidates = {}
    loans = {}
    for j, record in snapshot().items():
        st, restarts, tag = record
        loan = parse(j, tag)
        if (
            loan
            and st == 'R'
            and restarts == 0
            and loan['node'] == node
            and (slot is None or loan['slot'] == slot)
        ):
            candidates[j] = record
            loans[j] = loan
    if not candidates:
        return
    matched = []
    for server in ctl(uuid, 'get_server_list'):
        if not server.isdigit():
            continue
        for pid in ctl(uuid, 'get_client_list ' + server):
            if not pid.isdigit():
                continue
            j = client_job(int(pid))
            if j in candidates:
                matched.append((server, pid, j, loans[j]))
    if not matched:
        return

    peaks = None
    if len(matched) > 1:
        try:
            peaks = measure() if measure else {}
        except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError):
            peaks = {}
        matched.sort(key=lambda item: _borrower_rank(item, peaks), reverse=True)

    server, pid, j, loan = matched[0]
    # Require a running first attempt in the actual per-device MPS client list twice.
    if (
        snapshot().get(j) != candidates[j]
        or free_bytes() > HARD_FREE
        or pid not in ctl(uuid, 'get_client_list ' + server)
        or client_job(int(pid)) != j
    ):
        return
    try:
        if peaks is None:
            peaks = measure() if measure else {}
        over = over_budget(j, loan, peaks, at=time.time())
    except (OSError, TypeError, ValueError, KeyError, IndexError, AttributeError):
        over = None
    if over is None:
        logging.warning('Unverified VRAM peak JobId=%s: reclaim without automatic retry', j)
    retry = over is False
    if snapshot().get(j) != candidates[j] or free_bytes() > HARD_FREE or client_job(int(pid)) != j:
        return
    logging.warning('VRAM pressure <=100 MiB: reclaim loan JobId=%s retry=%s', j, retry)
    # Never signal a CPU process with outstanding MPS work. Slurm's
    # pre-termination hook handles the remaining clients and retries.
    if pid not in ctl(uuid, 'get_client_list ' + server) or client_job(int(pid)) != j:
        return
    try:
        if ctl(uuid, 'terminate_client ' + server + ' ' + pid) != ['0']:
            logging.warning('MPS cleanup unconfirmed for job %s, deferring to slurmd', j)
    finally:
        latest = snapshot().get(j)
        if latest == candidates[j]:
            if retry:
                try:
                    rpc('scontrol', 'requeuehold', 'incomplete', j)
                except (OSError, subprocess.SubprocessError):
                    latest = snapshot().get(j)
                    if latest == candidates[j]:
                        raise
            else:
                rpc('scancel', '--state=RUNNING', j)
        # If the terminated client exited before requeue, wait only for
        # that same attempt to finish. Never act on a different job.
        if latest and latest[0] == 'CG':
            for _ in range(8):
                time.sleep(0.25)
                latest = snapshot().get(j)
                if not latest or latest[0] != 'CG':
                    break
        if retry and latest == ('F', 0, candidates[j][2]):
            rpc('scontrol', 'requeuehold', j)
    return j


def _uuid_slots(node):
    try:
        state_p = Path('/run/lab-gpu-state') / (node + '.json')
        data = json.loads(state_p.read_text())
        if time.time() - float(data.get('timestamp', 0)) <= 120:
            return {
                g['uuid']: int(g.get('slurm_idx', g['index']))
                for g in data.get('gpus', [])
                if isinstance(g.get('uuid'), str)
            }
    except Exception:
        pass
    return {}


def watch(node):
    import ctypes
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lab_gpu_activity import devices
    from lab_vram_probe import job, Memory, Process, recent, sample

    lib, handles = devices()

    def read_free(h):
        mem = Memory()
        if (
            lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(mem))
            or not 0 < mem.total
            or mem.used > mem.total
        ):
            raise ValueError('missing NVML memory sample')
        return mem.free

    cooldown = {}
    while True:
        slots = _uuid_slots(node)
        for uuid, handle in handles.items():
            if uuid not in slots or time.monotonic() < cooldown.get(uuid, 0):
                continue
            try:
                free = lambda: read_free(handle)
                if free() <= HARD_FREE:
                    cooldown[uuid] = time.monotonic() + 2

                    def measure():
                        frames = recent()
                        current = sample(lib, handle, (Process * 1024)())
                        if current:
                            frames.append([int(time.time()), {uuid: current}])
                        return guard_peaks(frames, int(time.time()))

                    protect(
                        node,
                        uuid,
                        free,
                        job,
                        measure=measure,
                        slot=slots[uuid],
                    )
            except (ValueError, OSError, subprocess.SubprocessError):
                logging.exception('VRAM pressure check unavailable')
        time.sleep(0.5)


if __name__ == '__main__':
    import sys

    watch(sys.argv[1])
