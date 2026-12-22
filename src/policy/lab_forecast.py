"""Conditional runtime and physical-card release estimates for ranking only."""

from collections import Counter, defaultdict
import datetime
import math
import re
from statistics import median

HORIZONS = (1800, 3600, 7200, 14400, 28800, 86400)
WEIGHTS = (30, 25, 20, 12, 8, 5)


def keys(strict, aliases, node, mps, cpus, vram, limit):
    # Exact and repeat keys are private, cross-owner pools contain only shape.
    budget = 'short' if 0 < limit <= 1800 else 'medium' if 0 < limit <= 21600 else 'long'
    shape = (mps, min(5, max(0, cpus - 1).bit_length()), math.ceil(vram / 8), budget)
    groups = [f'exact:{strict}.{node}.{mps}']
    for prefix in ('repeat:', 'family:', 'hardware_pool:', 'cohort:'):
        groups.extend(k for k in aliases if k.startswith(prefix))
    groups.extend(
        [
            f'node:{node}:{shape}',
            f'pool:{shape}',
            f'device:{node}:{mps}:{budget}',
            f'mode:{mps}:{budget}',
            f'limit:{budget}',
            'global:all',
        ]
    )
    return groups


def samples(rows, now, owner_parser, uid, nodes, families):
    """Keep neither raw names nor SubmitLine. Right-censor active and timed-out runs."""
    records = {}
    for line in rows:
        parts = line.split('|', 12)
        if len(parts) != 13:
            continue
        j, state, begin, end, elapsed, node, user_id, restarts, user, cpu, limit, name, cmd = parts
        if (
            not j.isdigit()
            or user_id != uid
            or node not in nodes
            or restarts != '0'
            or user != '_labdispatch'
            or state not in ('RUNNING', 'COMPLETED', 'TIMEOUT')
        ):
            continue
        label = cmd.rsplit('--comment=', 1)[-1]
        owner = owner_parser(cmd)
        key = re.search(r';LAB_KEY=([a-f0-9]{32});', label)
        width = re.search(r';LAB_VRAM=(\d+);', label)
        if not owner or not width or not key or 'LEGACY_HOLD' in label:
            continue
        try:
            start = int(datetime.datetime.fromisoformat(begin).timestamp())
            finish = (
                now if state == 'RUNNING' else int(datetime.datetime.fromisoformat(end).timestamp())
            )
            duration = int(elapsed)
            cpus, vram = int(cpu), int(width[1])
            seconds = int(limit) * 60
        except (ValueError, OverflowError, OSError):
            continue
        if not (
            0 < duration <= 30 * 86400
            and now - 30 * 86400 < finish <= now + 5
            and abs(finish - start - duration) <= (60 if state == 'RUNNING' else 5)
        ):
            continue
        mps = int(';LAB_MPS=1;' in label)
        aliases = families(owner, name, cpus, vram, mps, node)
        groups = keys(key[1], aliases, node, mps, cpus, vram, seconds)
        records[j, start] = [j, start, duration, state == 'COMPLETED', groups]
    return list(records.values())


def index(rows):
    pools = defaultdict(list)
    for job, start, duration, event, groups in rows:
        for group in groups:
            pools[group].append((duration, event, job, start))
    return pools


def conditional(rows, age, skip):
    # KM conditional on T > age. Tied failures leave the risk set after events.
    counts = Counter()
    events = Counter()
    for duration, observed, job, start in rows:
        if duration <= age or (job, start) == skip:
            continue
        counts[duration] += 1
        events[duration] += int(observed)
    risk = n = sum(counts.values())
    completed = sum(events.values())
    survival = 1.0
    curve = []
    for duration in sorted(counts):
        if events[duration]:
            survival *= 1 - events[duration] / risk
            curve.append((duration - age, 1 - survival))
        risk -= counts[duration]
    return n, completed, curve


def _progress_rows(points, start, now):
    return _valid_rows(points, max(start, now - 1800), now)


def _valid_rows(points, start, now):
    if not isinstance(points, list) or any(
        not isinstance(p, list) or len(p) != 3 or not all(type(x) is int for x in p)
        or not 0 <= p[1] <= p[2] <= 10**15 or not p[2] for p in points
    ):
        return []
    return [p for p in points if start <= p[0] <= now]


def merge_points(saved, incoming, start, now):
    """Bounded controller history. Retain one origin and two hours of deltas."""
    rows = _valid_rows(saved, start, now)
    for p in _valid_rows(incoming, start, now):
        if rows:
            t, x, total = rows[-1]
            if p[0] <= t:
                continue
            if p[2] != total or p[1] < x:
                rows = []
            elif p[1] == x:
                continue
        rows.append(p)
    return rows[:1] + [p for p in rows[1:] if p[0] >= now - 7200][-241:]


def track(previous, live, ram, now):
    result = {}
    for j, v in live.items():
        if v.get('st') not in ('R', 'S', 'ST') or not v.get('start'):
            continue
        node, start = v['node'], v['start']
        old = previous.get(j, {})
        prior = old.get('points', []) if (old.get('node'), old.get('start')) == (node, start) else []
        packet = ram.get(node, {})
        new = (packet.get('items', {}).get('_progress', {}).get(j, [])
               if -3 <= now - packet.get('ts', 0) <= 60 else [])
        rows = merge_points(prior, new, start, now)
        if rows:
            result[j] = dict(node=node, start=start, points=rows)
    return result


def _progress_signal(points, start, now):
    """Blend seconds per unit of completed work, including validation time."""
    rows = _valid_rows(points, start, now)
    if len(rows) < 3 or now - rows[-1][0] > 120 or rows[-1][0] - rows[0][0] < 60:
        return None
    last, current, total = rows[-1]
    if current >= total or any(
        a[0] >= b[0] or a[1] >= b[1] or a[2] != total for a, b in zip(rows, rows[1:])
    ):
        return None
    costs = []
    for width, weight in ((300, 10), (900, 20), (1800, 25), (7200, 25), (None, 20)):
        first = rows[0] if width is None else next(p for p in rows if last - p[0] <= width)
        span = last - first[0]
        if span >= 60:
            coverage = min(1.0, span / width) if width else 1.0
            costs.append((span / (current - first[1]), weight * coverage))
    cost = math.fsum(c * w for c, w in costs) / math.fsum(w for _, w in costs)
    spread = max(c for c, _ in costs) / min(c for c, _ in costs)
    # Don't restore high confidence immediately after a gap, even if the
    # long-term rate is available. Limit extreme cross-window disagreement.
    recent = [p for p in rows if p[0] >= last - 1800]
    if spread > 3:
        return None
    weak = (len(recent) < 6 or last - recent[0][0] < 300 or spread > 1.5
            or any(b[0]-a[0] > 180 and b[0] > last-300 for a,b in zip(recent,recent[1:])))
    seconds = math.ceil((total - current) * cost - 1e-8) - (now - last)
    return (seconds, weak) if seconds > 0 else None


def progress(points, start, now):
    signal = _progress_signal(points, start, now)
    return signal[0] if signal else None


def sharing(past):
    """Matched solo/shared wall times. Count concurrent duplicates once."""
    rows = defaultdict(list)
    for r in sorted(past, key=lambda x: x['end']):
        if not r.get('perf_group') or not r.get('perf') or not r.get('seconds'):
            continue
        key = (r['perf'], len(r['perf_group']))
        if rows[key] and rows[key][-1][0] > r['end'] - r['seconds']:
            continue
        rows[key].append((r['end'], r['seconds']))
    ratios = {}
    for (key, count), values in rows.items():
        if count < 2:
            continue
        solo = [s for _, s in rows.get((key, 1), [])[-20:]]
        shared = [s for _, s in values[-20:]]
        if (
            min(len(solo), len(shared)) >= 3
            and max(solo) <= 2 * min(solo)
            and max(shared) <= 2 * min(shared)
        ):
            factor = min(2.0, max(1.0, median(shared) / median(solo)))
            # Apply contention only to a known solo baseline, never to a mixed pool.
            ratios[key, count] = (factor, solo)
    return ratios


def history(groups, pools, age, skip, matched):
    if matched:
        factor, solo = matched
        baseline = [(round(t * factor), True, None, None) for t in solo]
        n, done, curve = conditional(baseline, age, skip)
        if done >= 3:
            return 'matched', n, curve, factor
    for group in groups:
        method = group.partition(':')[0]
        n, done, curve = conditional(pools.get(group, ()), age, skip)
        if done >= (3 if method in ('exact', 'repeat') else 6):
            return method, n, curve, 1.0
    return None


def forecast(job, start, now, deadline, groups, pools, points=(), matched=None):
    """A probability curve is not an earliest-start guarantee."""
    age, cap = now - start, deadline - now
    if cap <= 0 or age < 0:
        return None
    slowdown = 1.0
    signal = _progress_signal(points, start, now)
    if signal:
        remaining, weak = signal
        # Observed speed already includes contention. Use a wide planning band.
        probs = [min(1.0, max(0.0, h / remaining - 0.5)) for h in HORIZONS]
        method, n = 'progress', len(points)
    else:
        prior = history(groups, pools, age, (job, start), matched)
        if prior is None:
            return None
        method, n, curve, slowdown = prior
        probs = [max((v for t, v in curve if t <= h), default=0.0) for h in HORIZONS]
        remaining = next((t for t, v in curve if v >= 0.5), cap)
        # Display flags only. Keep the existing queue ranking and probability curve.
        lower = next((t for t, v in curve if v >= 0.25), 0)
        upper = next((t for t, v in curve if v >= 0.75), None)
        weak = (method not in ('exact', 'repeat', 'matched') or n < 6
                or upper is None or upper > 2 * lower)
    return dict(
        method=method,
        n=n,
        eta=now + min(remaining, cap),
        capped=remaining >= cap,
        low_confidence=weak,
        # Display only. Never change confidence used for scheduling.
        has_progress=bool(_progress_rows(points, start, now)),
        slowdown=1.0 if method == 'progress' else round(slowdown, 3),
        prob=[1.0 if h >= cap else round(p, 5) for h, p in zip(HORIZONS, probs)],
    )


def prepare(live, allocations, ram, past, now, rows, parse_limit, record_key, tracked=None, factors_by_method=None):
    pools = index(rows)
    known = {(j, start): groups for j, start, _, _, groups in rows}
    factors = sharing(past.values())
    result = {}
    for (node, _), slot in allocations.items():
        jobs = {str(x['id']) for x in slot.get('user_jobs', [])}
        for j in jobs:
            v = live.get(j)
            if not v or v['st'] != 'R' or v['node'] != node or not v.get('start'):
                continue
            limit = parse_limit(v['limit'])
            if not limit or limit <= 0:
                continue
            groups = known.get((j, v['start'])) or keys(
                v['key'], (), node, v['mps'], v['cpus'], v['vram'], limit
            )
            key = record_key(v['perf'], node, v['mps'])
            entry = (tracked if tracked is not None else track({}, {j:v}, ram, now)).get(j, {})
            points = entry.get('points', [])
            paused = bool(points and now - points[-1][0] > 120)
            estimate = forecast(
                j,
                v['start'],
                now,
                v['start'] + limit,
                groups,
                pools,
                points,
                factors.get((key, len(jobs))),
            )
            if estimate:
                if not paused:
                    adjust_history(estimate, now, v['start'] + limit, factors_by_method or {}, now-v['start'])
                result[j] = dict(estimate, start=v['start'], node=node, paused=paused)
            elif paused:
                result[j] = dict(start=v['start'], node=node, paused=True, capped=True)
    return result


def release_curve(capacity, jobs, grants, now):
    """One Bernoulli trial per job, NOT per shard. Return P(free >= k)."""
    tails = [[] for _ in range(capacity + 1)]
    for i, h in enumerate(HORIZONS):
        held = sum(width for until, width in grants if until > now + h)
        dist = {0: 1.0}
        for width, probs in jobs:
            nxt = defaultdict(float)
            for used, mass in dist.items():
                nxt[used] += mass * probs[i]
                nxt[used + width] += mass * (1 - probs[i])
            dist = nxt
        for k in range(capacity + 1):
            tails[k].append(
                round(sum(v for used, v in dist.items() if capacity - held - used >= k), 5)
            )
    return tails


def benefit(card, need):
    curves = card.get('curves')
    if not curves:
        return 0
    return round(sum(p * w for p, w in zip(curves[need], WEIGHTS)), 2)

def cohort(method, age):
    return method + (':early' if age < 900 else ':middle' if age < 3600 else ':long')


def calibrate(path, now):
    """Fit on earlier completions. Validate on the following day, with one vote per run."""
    from contextlib import closing
    import sqlite3
    if not path.exists():
        return dict(ts=now, factors={})
    groups = defaultdict(lambda: (defaultdict(list),defaultdict(list)))
    split = now - 86400
    with closing(sqlite3.connect('file:' + str(path) + '?mode=ro',uri=True,timeout=.5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='samples'").fetchone():
            return dict(ts=now, factors={})
        raw = 'coalesce(raw_eta,eta)' if any(r[1]=='raw_eta' for r in db.execute(
            'pragma table_info(samples)')) else 'eta'
        for method,j,start,obs,pred,finish in db.execute(
            'SELECT method,job,start,observed,' + raw + ',finish FROM samples '
            "WHERE finish BETWEEN ? AND ? AND method NOT IN ('progress','missing') "
            'AND weak=1 AND observed < finish AND eta IS NOT NULL', (now-30*86400,now-1)):
            if pred and pred > obs and (finish < split or obs >= split):
                groups[cohort(method,obs-start)][int(obs>=split)][j,start].append(
                    (finish-obs,pred-obs))
    factors,validation = {},{}
    def loss(rows, scale):
        return sum(sum(abs(t-scale*p) for t,p in v)/len(v) for v in rows.values())/len(rows)
    for key,(train,test) in groups.items():
        if len(train)<10 or len(test)<5:
            continue
        factor = min((1,.95,1.05,.85,1.15,.75,1.25,.67,1.5), key=lambda k: loss(train,k))
        baseline,trial = loss(test,1),loss(test,factor)
        validation[key] = dict(train=len(train), test=len(test), candidate=factor,
                               original_mae=round(baseline,2), test_mae=round(trial,2))
        if trial < baseline*.95 and loss(train,factor) < loss(train,1)*.99:
            factors[key] = factor
    return dict(ts=now, factors=factors, validation=validation)


def adjust_history(row, now, deadline, factors, age):
    if row['method']=='progress' or row['capped'] or not row['low_confidence']:
        return
    factor = factors.get(cohort(row['method'],age), 1)
    if factor == 1 or not .67 <= factor <= 1.5:
        return
    row['raw_eta'] = row['eta']
    row['calibration'] = factor
    corrected = now + max(1, round((row['eta']-now)*factor))
    row.update(eta=min(deadline,corrected), capped=corrected>=deadline)
    old = row['prob']
    row['prob'] = [1.0 if now+h>=deadline else max(
        (p for t,p in zip(HORIZONS,old) if t*factor<=h and now+t<deadline), default=0.0)
        for h in HORIZONS]


def reconcile(path, records):
    """Backfill a previously recorded forecast only on an exact sacct attempt."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        for job,start,node,finish in records:
            if finish <= start:
                continue
            db.execute('UPDATE samples SET finish=? WHERE job=? AND start=? AND node=? '
                       'AND finish IS NULL AND observed>=start AND observed<?',
                       (finish, job, start, node, finish))
        return db.total_changes


def record_accuracy(path, live, estimates, completed, now):
    """One observation per five-minute age bucket, never feed outcomes back into ranking."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(path, timeout=0.2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS samples(
            job TEXT, start INTEGER, bucket INTEGER, node TEXT, profile TEXT,
            observed INTEGER, method TEXT, weak INTEGER, eta INTEGER, finish INTEGER,
            PRIMARY KEY(job,start,bucket))""")
        if not any(x[1]=='raw_eta' for x in db.execute('pragma table_info(samples)')):
            db.execute('ALTER TABLE samples ADD COLUMN raw_eta INTEGER')
        db.execute("""CREATE VIEW IF NOT EXISTS errors AS
            SELECT *, eta-finish AS signed_s, abs(eta-finish) AS absolute_s,
              100.0*abs(eta-finish)/(finish-observed) AS relative_pct,
              CASE WHEN 4*(observed-start)<finish-start THEN 'first_quarter'
                   WHEN 4*(observed-start)<3*(finish-start) THEN 'middle'
                   ELSE 'last_quarter' END AS phase
            FROM samples WHERE finish > observed AND eta IS NOT NULL""")
        db.execute("""CREATE VIEW IF NOT EXISTS summary AS
            SELECT node,profile,method,weak,phase,count(*) AS snapshots,
              count(DISTINCT job || '.' || start) AS runs,
              round(avg(absolute_s),1) AS mae_s, round(avg(relative_pct),2) AS mape_pct,
              round(avg(signed_s),1) AS bias_s, sum(signed_s>0) AS over, sum(signed_s<0) AS under
            FROM errors GROUP BY node,profile,method,weak,phase""")
        db.execute('''CREATE VIEW IF NOT EXISTS run_summary AS
            SELECT job,start,node,profile,count(*) AS snapshots, count(eta) AS predictions,
            round(avg(abs(eta-finish)),1) AS mae_s,
            round(avg(100.0*abs(eta-finish)/(finish-observed)),2) AS mape_pct,
            round(avg(eta-finish),1) AS bias_s,
            round(100.0*sum(eta>finish)/count(eta),1) AS over_pct,
            round(100.0*sum(eta<finish)/count(eta),1) AS under_pct
            FROM samples WHERE finish > observed GROUP BY job,start,node,profile''')
        for key, result in completed.items():
            j, start = key.split('.')
            if result['state'] == 'COMPLETED' and result.get('finished_at', 0) > int(start):
                db.execute('UPDATE samples SET finish=? WHERE job=? AND start=? AND finish IS NULL',
                           (result['finished_at'],j,int(start)))
            else:
                db.execute('DELETE FROM samples WHERE job=? AND start=? AND finish IS NULL',(j,int(start)))
        for j,v in live.items():
            if v.get('st') != 'R' or not 0 < v['start'] <= now:
                continue
            e = estimates.get(j) or {}
            valid = (e.get('node') == v['node'] and e.get('start') == v['start']
                     and e.get('capped') is False and e.get('eta',0) > now and not e.get('paused'))
            db.execute("""INSERT INTO samples (job,start,bucket,node,profile,observed,method,weak,eta,finish,raw_eta) VALUES (?,?,?,?,?,?,?,?,?,NULL,?)
                ON CONFLICT(job,start,bucket) DO UPDATE SET observed=excluded.observed,
                method=excluded.method,weak=excluded.weak,eta=excluded.eta,raw_eta=excluded.raw_eta
                WHERE samples.eta IS NULL AND excluded.eta IS NOT NULL AND samples.finish IS NULL""",
                (j,v['start'],(now-v['start'])//300,v['node'],v['perf'],now,
                 e.get('method') if valid else 'missing',e.get('low_confidence') if valid else None,
                 e.get('eta') if valid else None,e.get('raw_eta') if valid else None))
        if now // 3600 != db.execute('PRAGMA user_version').fetchone()[0]:
            db.execute('DELETE FROM samples WHERE observed<?',(now-30*86400,))
            db.execute('PRAGMA user_version=%d' % (now//3600))
