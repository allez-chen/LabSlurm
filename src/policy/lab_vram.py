"""Private VRAM measurements; any live offer requires separate controller validation."""
import math
from collections import Counter, defaultdict
from statistics import median
from lab_vram_loan import required_shards, stable, warmup

WINDOWS = (300, 1800, 7200)
KEEP = 30 * 86400


def quant(values, q):
    return sorted(values)[math.ceil(len(values) * q) - 1] if values else None


def ingest(r, ts, mib, clients):
    if ts <= r.get('last', 0) or ts < r['start'] or not 0 < mib <= 1048576:
        return
    r.setdefault('first', ts)
    dt = ts - r.get('last', ts)
    if dt > 3 or 'observed_since' not in r:
        r['observed_since'] = ts
    r['gap'] = max(r.get('gap', 0), dt)
    if 0 < dt <= 2:
        r['jump'] = max(r.get('jump', 0), mib - r['current'])
    r.update(last=ts, current=mib, peak=max(mib, r.get('peak', 0)),
             clients=max(clients, r.get('clients', 0)), samples=r.get('samples', 0) + 1)
    if ts - r['start'] < 300:
        r['startup'] = max(mib, r.get('startup', 0))
    hist = r.setdefault('hist', {})
    bucket = str((mib + 15) // 16 * 16)
    hist[bucket] = hist.get(bucket, 0) + 1
    curve = r.setdefault('curve', [])
    if not curve or ts // 30 != curve[-1][0] // 30:
        curve.append([ts, mib])
        del curve[:-241]
    else:
        curve[-1][1] = max(curve[-1][1], mib)


def trends(r):
    result = {}
    for w in WINDOWS:
        points = [(t, v) for t, v in r['curve'] if t >= r['last'] - w]
        if len(points) < w / 30 * .8 or points[-1][0] - points[0][0] < w * .8:
            continue
        # Median endpoint bands reject isolated checkpoint spikes.
        n = max(2, len(points) // 5)
        a, b = points[:n], points[-n:]
        delta = median(v for _, v in b) - median(v for _, v in a)
        elapsed = median(t for t, _ in b) - median(t for t, _ in a)
        result[str(w)] = round(delta * 3600 / elapsed, 1)
    return result


def summary(r):
    out = {k: v for k, v in r.items() if k not in ('curve', 'hist')}
    seen = 0
    for val, count in sorted((int(k), n) for k, n in r['hist'].items()):
        seen += count
        for pct in (50, 95, 99):
            if seen >= pct * r['samples'] / 100:
                out.setdefault('p' + str(pct), min(val, r['peak']))
    out['growth_mib_h'] = trends(r)
    out['rising'] = any(v > max(256, r['peak'] * .05) for v in out['growth_mib_h'].values())
    return out


def finish(r, end, state):
    out = summary(r)
    duration = end - r['start']
    out.update(end=end, state=state, complete=bool(
        state == 'COMPLETED' and duration >= 300 and r['first'] <= r['start'] + 60
        and 0 <= end - r['last'] <= 60 and r['gap'] <= 60
        and r['samples'] >= duration * .9 and not r.get('oom')))
    return out


def predict(history):
    # Incomplete runs can raise the safety floor but cannot certify a profile.
    peaks = [v['peak'] for v in history if v['complete']]
    bad = any(v.get('oom') or v.get('rising') or v.get('clients', 1) != 1 for v in history)
    high = max((v['peak'] for v in history), default=0)
    return dict(oom=any(v.get('oom') for v in history), runs=len(peaks), peak_p95=quant(peaks, .95), observed_max=high,
                predicted_mib=max(high + 1024, math.ceil(high * 1.1)) if high else None,
                evidence='risk' if bad else 'limited' if len(peaks) < 3 else 'historical')


def replay(trace, capacity, candidate, reserve):
    """Replay full incoming demand against measured whole-device usage, in MiB."""
    if not trace or candidate <= 0:
        return None
    peak = max(trace)
    return dict(samples=len(trace), peak=peak, p999=quant(trace, .999),
                worst_free=capacity - peak - candidate,
                unsafe_samples=sum(x + candidate + reserve > capacity for x in trace),
                exceeds_physical=sum(x + candidate > capacity for x in trace))


def ingest_packets(state, now, live, ram):
    active = state.setdefault('active', {})
    traces = state.setdefault('traces', {})
    for node, packet in ram.items():
        payload = packet.get('items', {})
        if not -3 <= now - packet.get('ts', 0) <= 45:
            continue
        for ts, cards in payload.get('_vram', []):
            if not 0 <= now - ts <= 90:
                continue
            maxima = {}
            for uuid, (capacity, used, jobs) in cards.items():
                if not 0 < used <= capacity <= 1048576:
                    continue
                trace = traces.setdefault(uuid, [])
                if trace and trace[-1][0] >= ts:
                    continue
                ids = sorted(jobs)
                trace.append([ts, used, ids])
                del trace[:-600]
                for j, (mib, clients) in jobs.items():
                    v = live.get(j, {})
                    if v.get('node') != node or v.get('st') not in ('R', 'CG', 'ST'):
                        continue
                    if not 0 < v['start'] <= ts or not 0 < mib <= capacity:
                        continue
                    k = j + '.' + str(v['start'])
                    r = active.setdefault(k, dict(job=j, start=v['start'], acct=v['acct'], node=node,
                                                  uuid=uuid, key=v['key'] + '.' + node + '.' + str(v['mps']),
                                                  request=v['vram']))
                    if k not in maxima or mib > maxima[k][0]:
                        maxima[k] = (mib, clients, uuid)
            for k, (mib, clients, uuid) in maxima.items():
                r = active[k]
                if ts > r.get('last', 0):
                    r['uuid'] = uuid
                    ingest(r, ts, mib, clients)
        for j, t, code in payload.get('_job_events', []):
            if isinstance(code, str) and code.startswith('diag:') and code.endswith(':gpu_oom'):
                k = str(j) + '.' + code[5:-8]
                r = active.get(k) or state.get('past', {}).get(k)
                if r and r['node'] == node and r['job'] == str(j) and r['start'] <= t:
                    r['oom'] = True


def advance(state, live, ram, done, now):
    ingest_packets(state, now, live, ram)
    active = state['active']
    past = state.setdefault('past', {})
    for k, r in list(active.items()):
        closed = done.get(k)
        if closed and closed['account'] == r['acct']:
            past[k] = finish(r, closed['end'], closed['state'])
            del active[k]
        elif now - r['last'] > 86400:
            past[k] = finish(r, r['last'], 'INCOMPLETE')
            del active[k]
    state['past'] = {k: r for k, r in past.items() if now - r['end'] < KEEP}
    by_key = defaultdict(list)
    for r in state['past'].values():
        by_key[r['key']].append(r)
    profiles = {k: predict(group) for k, group in by_key.items()}
    for key, expiry in state.get('prior_oom', {}).items():
        if expiry > now:
            profiles.setdefault(key, predict([])).update(oom=True, evidence='risk')
    current = {}
    for r in active.values():
        if now - r['last'] > 45:
            continue
        row = summary(r)
        pred = profiles.get(r['key'], predict([]))
        growth = max([0, *row['growth_mib_h'].values()])
        row['projection_mib'] = max(pred['predicted_mib'] or 0, r['peak'],
                                    math.ceil(r['current'] + growth / 6))
        row['evidence'] = pred['evidence']
        row['complete_runs'] = pred['runs']
        current[r['job']] = row
    return dict(ts=now, active=current, profiles=profiles, archived=len(state['past']))


def shadow(now, report, traces, queue, gpu, alloc, reserve=4096):
    import lab_plan
    from lab_ram import gpu_holds
    rows = []
    for node, packet in gpu.items():
        if node not in lab_plan.HARDWARE:
            continue
        slots = lab_plan.HARDWARE[node][0] // 4
        if not packet.get('probe_ok') or not packet.get('apps_query_ok'):
            continue
        if not -3 <= now - packet.get('data_timestamp', 0) <= 45:
            continue
        try:
            isolated = gpu_holds(node)
        except (OSError, ValueError):
            continue
        for g in packet['gpus']:
            if g.get('uuid') in isolated:
                continue
            slot = alloc.get((node, int(g['slurm_idx'])), {})
            members = sorted(str(x['id']) for x in slot.get('user_jobs', []))
            if not members or slot.get('exclusive') or slot.get('hold_jids'):
                continue
            trace = traces.get(g['uuid'], [])
            series = []
            for ts, used, ids in reversed(trace):
                if (members != ids or now - ts > 600 or (series and series[-1][0] - ts > 3)
                        or any(report['active'].get(j, {}).get('start', now + 1) > ts for j in ids)):
                    break
                series.append((ts, used))
            if not series or now - series[0][0] > 45:
                continue
            total = int(g['mem_total_mib'])
            committed = int(slot.get('used_shards', 0)) * 4096
            if not committed:
                continue
            resident = [report['active'].get(j, {}) for j in members]
            # Only the replay arithmetic is shared across equal-width requests.
            # Never share admission reasons, candidate history, cards or ticks.
            by_width = {}
            trace_used = [used for _, used in series]
            for request in queue:
                if request.get('gpus',1) != 1 or node not in request['nodes'] or not request['width'] or not request['priority']:
                    continue
                limits = request.get('reuse_only', {})
                if node in limits and int(g['slurm_idx']) not in limits[node]:
                    continue
                incoming = request['width'] * 4096
                if incoming >= total or committed + incoming <= slots * 4096:
                    continue
                if incoming not in by_width:
                    by_width[incoming] = replay(trace_used, total, incoming, reserve)
                test = by_width[incoming]
                notes = []
                if test['unsafe_samples']:
                    notes.append('capacity')
                if len(series) < 300:
                    notes.append('short_window')
                if any(not stable(r, now) for r in resident):
                    notes.append('startup')
                if any(r.get('oom') for r in resident):
                    notes.append('gpu_oom')
                if any(r.get('rising') for r in resident):
                    notes.append('growth')
                if any(r.get('evidence') not in ('historical', 'limited') for r in resident):
                    notes.append('resident_risk')
                if any(r.get('clients', 0) != 1 for r in resident):
                    notes.append('client_count')
                if g.get('legacy_pids'):
                    notes.append('external_context')
                overhead = max(0, series[0][1] - sum(r.get('current', 0) for r in resident))
                if overhead + sum(r.get('projection_mib', 0) for r in resident) + incoming + reserve > total:
                    notes.append('projected_peak')
                if not request.get('mps') or not g['slurm_pids'] or not all('M' in p.get('type','') for p in g['slurm_pids']):
                    notes.append('mode')
                key = request.get('key', '') + '.' + node + '.' + str(request.get('mps'))
                candidate = report['profiles'].get(key, {})
                if candidate.get('oom'):
                    notes.append('candidate_oom')
                if not request.get('key') or candidate.get('evidence') == 'risk':
                    notes.append('candidate_risk')
                if (candidate.get('predicted_mib') or 0) > incoming:
                    notes.append('candidate_peak')
                rows.append(dict(node=node, gpu=g['index'], slot=int(g['slurm_idx']), pending=request['id'], members=members,
                                 request=incoming, reserved=committed, capacity=total, slots=slots, reasons=notes,
                                 warmup_seconds=max(map(warmup, resident)),
                                 candidate_runs=candidate.get('runs', 0),
                                 **test))
    # The comparison never writes grants. Counts are alternatives, not independent starts.
    for row in rows:
        row['needed_shards'] = required_shards(row)
        row['physical_shards'] = max(0, row['slots'] - row['reserved']//4096)
    comparison = {}
    for limit in (1, 2):
        fit = [r for r in rows if 1 <= r['needed_shards'] <= limit]
        passed = [r for r in fit if not r['reasons']]
        comparison[str(limit)] = dict(
            feasible_width=len(fit), memory_pass=len(passed),
            distinct_jobs=len({r['pending'] for r in passed}),
            distinct_cards=len({(r['node'],r['slot']) for r in passed}),
        )
    return dict(ts=now, memory_only=True, reserve_mib=reserve, rows=rows, comparison=comparison,
                counts=dict(Counter(reason for r in rows for reason in r['reasons'])))
