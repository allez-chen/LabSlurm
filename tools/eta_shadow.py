"""Private forecast comparison. No scheduler changes or writes to live forecast files."""

import json
import math
from pathlib import Path
import runpy
import sys
import time
from statistics import median

BASE = Path('/opt/lab-slurm/bin')
STATE = Path('/var/lib/lab-eta-shadow')
LIVE = Path('/var/lib/lab-auto')


def track(record, sample, start, now, group):
    if record.get('group') != group:
        record.update(group=group, points=[])
    if not isinstance(sample, list) or len(sample) != 5:
        return
    begin, stamp, unit, current, total = sample
    if (
        not all(type(n) is int for n in (begin, stamp, current, total))
        or not isinstance(unit, str)
        or begin != start
        or not max(start, now - 120) <= stamp <= now
        or not 0 < current <= total <= 10**14
    ):
        return
    points = record.setdefault('points', [])
    if points:
        last, step, goal = points[-1]
        if stamp <= last:
            return
        if (
            record.get('unit') != unit
            or total != goal
            or current < step
            or stamp - last > 180
        ):
            points = []
        elif step == current:
            return
    record.update(
        unit=unit,
        points=[p for p in points if p[0] >= now - 1800][-60:]
        + [[stamp, current, total]],
    )


def blend(prior, observed, points, matched):
    """Geometric shrinkage. Limit the weight of broad, unrelated historical pools."""
    if not observed:
        return prior
    if not prior:
        return observed
    span = points[-1][0] - points[0][0]
    w = min(0.9, 0.35 + span / 2400)
    if not matched:
        w = max(0.8, w)
    return round(math.exp(w * math.log(observed) + (1 - w) * math.log(prior)))


def factor(history, profile, before, after, matched=None):
    """Matched wall-time ratio. Do not charge the current sharing penalty twice."""

    def typical(group):
        times = history.get((profile, tuple(sorted(group))), [])
        if len(times) >= 3 and min(times) > 0 and max(times) <= min(times) * 1.5:
            return median(times)

    a, b = typical(before), typical(after)
    if (not a or not b) and matched:
        # Only fall back to size on the same device/mode with a stable solo reference.
        def by_size(group):
            if len(group) == 1:
                return 1.0
            if any(key.split('.')[-1] != profile.split('.')[-1] for key in group):
                return None
            return matched.get((profile, len(group)), (None,))[0]

        a, b = by_size(before), by_size(after)
    if not a or not b or not 0.5 <= b / a <= 2:
        return None
    return b / a


def simulate(active, waiting, capacity, history, matched=None):
    """Advance to the next release or candidate arrival, using only feasible shard counts."""
    jobs = {k: dict(v) for k, v in active.items()}
    waiting = [dict(q) for q in waiting]
    now = 0
    ends = {}
    changes = set()
    unsupported = set()
    joins = 0
    while jobs and len(ends) < len(active):
        step = min(min(v['left'], v['cap'] - now) for v in jobs.values())
        future = [v['at'] - now for v in waiting if v['at'] > now]
        free = capacity - sum(v['width'] for v in jobs.values())
        ready = waiting and waiting[0]['at'] <= now and waiting[0]['width'] <= free
        dt = 0 if ready else min([step] + future)
        now += dt
        old = [v['profile'] for v in jobs.values()]
        for k, v in list(jobs.items()):
            v['left'] -= dt
            if v['left'] <= 0 or now >= v['cap']:
                if k in active:
                    ends[k] = now
                del jobs[k]
        if not jobs:
            break
        survivors = set(jobs)
        while waiting and waiting[0]['at'] <= now:
            q = waiting[0]
            if sum(v['width'] for v in jobs.values()) + q['width'] > capacity:
                break
            waiting.pop(0)
            q['cap'] += now
            jobs[q['id']] = q
            joins += 1
        new = [v['profile'] for v in jobs.values()]
        if sorted(old) == sorted(new):
            continue
        for k in survivors:
            v = jobs[k]
            if not v.get('measured'):
                continue
            scale = factor(history, v['profile'], old, new, matched)
            if not scale:
                unsupported.add(k)
                v['measured'] = False
                continue
            v['left'] = max(1, round(v['left'] * scale))
            changes.add(k)
    return ends, changes, unsupported, joins


def forecasts(now, learn, db):
    import lab_pending as pending
    import lab_forecast as fc
    import lab_auto as auto

    read = learn['read']
    live, _, snapshot = learn['queue_snapshot']()
    slots = learn['query_slurm_gres_allocations'](timeout=3)
    private = {
        n: read(Path('/run/lab-private-ram') / (n + '.json')) for n in learn['NODES']
    }
    past = read(LIVE / 'history.json').get('past', {})
    combos = learn['histories'](past.values())
    sharing = fc.sharing(past.values())
    cache = read(LIVE / 'survival.json')
    if not 0 <= now - cache.get('ts', 0) < 900:
        return {}
    rows = cache['records']
    pools = fc.index(rows)
    keys = {(j, s): g for j, s, _, _, g in rows}
    actual = read(LIVE / 'forecast.json')
    baseline = actual.get('jobs', {}) if 0 <= now - actual.get('ts', 0) < 60 else {}
    aged = read(LIVE / 'aged.json')
    plans = aged.get('jobs', {}) if 0 <= now - aged.get('ts', 0) < 35 else {}
    guard = read(LIVE / 'whole.json')
    fences = guard.get('nodes', {}) if 0 <= now - guard.get('ts', 0) < 35 else {}
    queue = sorted(pending.pending(snapshot), key=pending.queue_order)
    results = {}

    def profile(j, n):
        return auto.record_key(live[j]['perf'], n, live[j]['mps'])

    for (node, idx), slot in slots.items():
        members = {str(x['id']) for x in slot.get('user_jobs', [])}
        if (
            not members
            or slot.get('hold_jids')
            or any(
                live.get(k, {}).get('st') != 'R' or live[k]['node'] != node
                for k in members
            )
        ):
            continue
        host = private[node]
        if not -3 <= now - host.get('ts', 0) < 60:
            continue
        cap = pending.plan.HARDWARE[node][0] // 4
        group = sorted(k + '-' + str(live[k]['start']) for k in members)
        active = {}
        for j in members:
            v = live[j]
            start = v['start']
            limit = pending.seconds(v['limit'])
            if not limit or not 0 < start <= now < start + limit:
                continue
            remaining = start + limit - now
            g = keys.get((j, start)) or fc.keys(
                v['key'], (), node, v['mps'], v['cpus'], v['vram'], limit
            )
            prior = fc.forecast(
                j,
                start,
                now,
                start + limit,
                g,
                pools,
                matched=sharing.get((profile(j, node), len(members))),
            )
            old = baseline.get(j, {})
            if old.get('start') != start or old.get('node') != node:
                old = {}
            raw = prior['eta'] - now if prior else None
            key = j + '_' + str(start)
            rec = db.setdefault(key, dict(start=start, snapshots=[]))
            rec['last'] = now
            track(rec, host['items'].get('_eta_shadow', {}).get(j), start, now, group)
            pts = rec.get('points', [])
            estimate = fc.progress(pts, start, now)
            if estimate:
                estimate = min(estimate, remaining)
            combined = blend(
                raw,
                estimate,
                pts,
                bool(prior and prior['method'] in ('exact', 'repeat', 'matched')),
            )
            results[j] = dict(
                key=key,
                historical=raw,
                baseline=max(1, old['eta'] - now) if old else None,
                log=estimate,
                blend=combined,
                points=len(pts),
                conflict=bool(
                    raw and estimate and max(raw, estimate) > 3 * min(raw, estimate)
                ),
                history_source=prior['method'] if prior else None,
                shared=len(members) > 1,
            )
            width = sum(
                cap if x.get('exclusive') else int(x.get('shards', 0))
                for x in slot['user_jobs']
                if str(x['id']) == j
            )
            if width:
                active[j] = dict(
                    width=width,
                    left=combined or remaining,
                    cap=remaining,
                    profile=profile(j, node),
                    measured=bool(estimate),
                )
        if set(active) != members or sum(v['width'] for v in active.values()) > cap:
            continue
        waiting = []
        fence = fences.get(node, {})
        protected = fence.get('phase') == 2 and fence.get('index') == idx
        for q in queue:
            j = q['id']
            target = plans.get(j, {})
            if (
                protected
                or not q['width']
                or j not in live
                or live[j]['st'] != 'PD'
                or target.get('node') != node
                or target.get('index') != idx
                or target.get('submitted') != q['start']
                or target.get('width') != q['width']
                or not q['limit']
            ):
                continue
            v = live[j]
            groups = fc.keys(
                v['key'], (), node, v['mps'], v['cpus'], v['vram'], q['limit']
            )
            life = fc.forecast(j, now, now, now + q['limit'], groups, pools)
            if not life:
                continue
            waiting.append(
                dict(
                    id=j,
                    at=max(0, target['eta'] - now, q['expected'] - now),
                    width=q['width'],
                    profile=profile(j, node),
                    left=life['eta'] - now,
                    cap=q['limit'],
                )
            )
        solo = simulate(active, [], cap, combos, sharing)[0]
        plan, changes, unknown, joins = simulate(active, waiting, cap, combos, sharing)
        for j in active:
            if not results[j]['blend']:
                continue
            results[j].update(
                exits=solo[j],
                planned=plan[j],
                adjusted=j in changes,
                unverified=j in unknown,
                arrivals=joins,
                peers_without_eta=sum(
                    not results[k]["blend"] for k in active if k != j
                ),
            )
    return results


def score(db, rows):
    completed = {
        j + '_' + str(start): start + seconds for j, start, seconds, ok, _ in rows if ok
    }
    scores = []
    for key, rec in db.items():
        end = completed.get(key)
        if not end:
            continue
        errors = [[v - end for v in times] for t, times in rec['snapshots'] if t < end]
        if errors:
            scores.append(
                [
                    (
                        sum(abs(x) for x in col) / len(col),
                        sum(x < 0 for x in col) / len(col),
                    )
                    for col in zip(*errors)
                ]
            )
    report = {'completed': len(scores)}
    for name, column in zip(
        ('historical', 'baseline', 'log', 'blend', 'exits', 'planned'), zip(*scores)
    ):
        mae, early = zip(*column)
        report[name] = dict(
            mae_seconds=round(sum(mae) / len(mae)),
            early_fraction=round(sum(early) / len(early), 3),
            p90_job_mae_seconds=round(sorted(mae)[math.ceil(0.90 * len(mae)) - 1]),
        )
    return report


def main():
    sys.path.insert(0, str(BASE))
    import lab_drain, lab_failure

    if not lab_drain._leader(lab_failure.NODE):
        return
    learn = runpy.run_path(str(BASE / 'lab-auto-learn.py'))
    now = int(time.time())
    db = {
        k: v
        for k, v in learn['read'](STATE / 'samples.json').items()
        if now - v['last'] < 30 * 86400
    }
    out = forecasts(now, learn, db)
    for v in out.values():
        samples = db[v['key']]['snapshots']
        if all(
            v.get(n)
            for n in ('historical', 'baseline', 'log', 'blend', 'exits', 'planned')
        ) and (not samples or now - samples[-1][0] >= 300):
            samples.append(
                [
                    now,
                    [
                        now + v[n]
                        for n in (
                            'historical',
                            'baseline',
                            'log',
                            'blend',
                            'exits',
                            'planned',
                        )
                    ],
                ]
            )
    rows = learn['read'](LIVE / 'survival.json').get('records', [])
    report = score(db, rows)
    # Restrict the attribution test to paired snapshots where scenarios differ.
    for group, left, right in [('peer_effect', 3, 4), ('queue_effect', 4, 5)]:
        subset = {
            k: {
                'snapshots': [
                    (ts, times)
                    for ts, times in v['snapshots']
                    if times[left] != times[right]
                ]
            }
            for k, v in db.items()
        }
        report[group] = score(subset, rows)
    learn['save'](STATE / 'samples.json', db)
    learn['save'](STATE / 'report.json', dict(ts=now, metrics=report, jobs=out))


if __name__ == '__main__':
    main()
