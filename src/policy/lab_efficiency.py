"""Bounded controller-only speed observations and job/card placement hints."""

from collections import defaultdict
from statistics import median
import math
import re

import lab_auto as auto


def speed(points, since, now):
    """Fraction of a run per second, only inside one stable group."""
    clean = [p for p in points if len(p) == 3 and max(since, now - 360) <= p[0] <= now]
    if len(clean) < 3 or now - clean[-1][0] > 90 or clean[-1][0] - clean[0][0] < 60:
        return
    total = clean[0][2]
    if any(
        not (0 < b[0] - a[0] <= 150 and 0 <= a[1] < b[1] <= total == b[2])
        for a, b in zip(clean, clean[1:])
    ):
        return
    value = (clean[-1][1] - clean[0][1]) / total / (clean[-1][0] - clean[0][0])
    if math.isfinite(value) and value > 0:
        return value


def observe(state, live, groups, tracked, now):
    """One vote per attempt and co-location mix. No training files or raw commands."""
    records = state.get('rates', {})
    current = {}
    for (node, idx), (ids, keys, _) in groups.items():
        tag = node + '/' + str(idx)
        identity = [[j, live[j]['start']] for j in ids]
        old = state.get('cards', {}).get(tag, {})
        same = old.get('ids') == identity and 0 <= now - old.get('ts', 0) <= 45
        since = old['since'] if same else now
        current[tag] = dict(since=since, ids=identity, ts=now)
        for j, k in zip(ids, keys):
            entry = tracked.get(j, {})
            if (entry.get('node'), entry.get('start')) != (node, live[j]['start']):
                continue
            rate = speed(entry.get('points', []), since + 30, now)
            if rate:
                token = f"{j}.{entry['start']}:{','.join(sorted(keys))}"
                records[token] = [now, k, sorted(keys), rate]
    kept = sorted(
        (k for k, v in records.items() if 0 <= now - v[0] <= 7 * 86400), key=lambda k: records[k][0]
    )[-4096:]
    state.update(cards=current, rates={k: records[k] for k in kept})
    history = defaultdict(list)
    for k in kept:
        _, subject, group, rate = records[k]
        history[subject, tuple(group)].append(1 / rate)
    return history


def predict(history, keys, incoming):
    """Conservative incremental throughput, expressed in solo equivalents."""
    before, after = [], []
    both = keys + [incoming]
    for i, key in enumerate(both):

        def costs(group):
            seq = history.get((key, tuple(sorted(group))), [])[-16:]
            if len(seq) >= 2 and min(seq) > 0 and max(seq) <= 1.25 * min(seq):
                return seq

        solo, shared = costs([key]), costs(both)
        if not solo or not shared:
            return
        if i < len(keys):
            base = costs(keys)
            if not base:
                return
            before.append(median(solo) / min(base))
        after.append(median(solo) / max(shared))
    delta = sum(after) - sum(before)
    loss = max(1 - y / x for x, y in zip(before, after))
    return dict(delta=round(delta, 4), gain=delta / sum(before), loss=loss)


def grade(pred):
    if pred['gain'] < 0.05 or pred['loss'] > 0.20:
        return -1
    if pred['gain'] >= 0.15 and pred['loss'] <= 0.10:
        return 2
    return 1


def groups(live, gpu, alloc, now, blocked):
    ready = {}
    for node, d in gpu.items():
        t = min(d.get('timestamp', 0), d.get('data_timestamp', 0))
        if not d.get('probe_ok') or not d.get('apps_query_ok') or not 0 <= now - t <= 25:
            continue
        for g in d.get('gpus', []):
            idx = g['slurm_idx']
            slot = alloc.get((node, idx), {})
            ids = sorted({str(x['id']) for x in slot.get('user_jobs', [])})
            procs = g.get('slurm_pids', [])
            if (
                not 1 <= len(ids) <= 3
                or slot.get('exclusive')
                or slot.get('hold_jids')
                or blocked(g, now)
                or not all('M' in p['type'] for p in procs)
                or set(ids) != {str(p['job_id']) for p in procs}
            ):
                continue
            if not all(
                j in live
                and live[j]['st'] == 'R'
                and live[j]['node'] == node
                and live[j]['mps'] == 1
                and now - live[j]['start'] >= 30
                for j in ids
            ):
                continue
            ready[node, idx] = (
                ids,
                [auto.record_key(live[j]['key'], node, 1) for j in ids],
                [auto.record_key(live[j]['perf'], node, 1) for j in ids],
            )
    return ready


def publish(now, live, gpu, alloc, tracked, past, state, root, save, blocked):
    ready = groups(live, gpu, alloc, now, blocked)
    rates = observe(state, live, ready, tracked, now)
    signals, evidence = defaultdict(dict), defaultdict(int)
    predictions = {}

    def cached(source, peers, incoming):
        marker = (id(source), tuple(peers), incoming)
        if marker not in predictions:
            predictions[marker] = predict(source, peers, incoming)
        return predictions[marker]
    for j, v in live.items():
        if v['st'] != 'PD' or not v['auto'] or v['mps'] != 1 or not v['submitted']:
            continue
        for (n, idx), (ids, keys, profiles) in ready.items():
            if not 0 <= idx < 32 or n not in v.get('candidates', []):
                continue
            key = auto.record_key(v['key'], n, 1)
            pred = cached(rates, keys, key)
            source = 'progress'
            if not pred:
                pred = cached(past, keys, key)
                source = 'duration'
            if not pred:
                pred = cached(past, profiles, auto.record_key(v['perf'], n, 1))
                source = 'family'
            if pred:
                evidence[source] += 1
                tier = grade(pred)
                if source == 'family':
                    tier = min(1, tier)
                score = round(100 * max(-1, min(1, pred['delta'])))
                signals[j, n][idx] = f"{auto.signature(ids)}:{tier}:{score}"
    wanted = set()
    for (j, n), values in signals.items():
        path = root / f'eff-{j}.{n}'
        wanted.add(path)
        body = ' '.join(values.get(i, '0:0:0') for i in range(max(4, len(gpu[n]["gpus"]))))
        save(path, f"{now} {live[j]['submitted']} {live[j]['key']} {body}\n", True)
    for path in root.glob('eff-*'):
        if path not in wanted and re.fullmatch(r'eff-\d+\.[a-z0-9]+', path.name):
            path.unlink(missing_ok=True)
    state.update(ts=now, hints=len(signals), sources=dict(evidence))


def permits(now, state, targets, cards):
    """One nonrenewable, fixed lending horizon per waiting attempt.

    No clock starts until the same fragmented card has been observed for
    five minutes. The native plugin rechecks capacity, hard limit and holds.
    """
    result = {k: v for k, v in state.items() if 0 <= now - v['last'] <= 86400}
    for jid, entry in targets.items():
        if entry.get('indices'):
            continue  # no partial lending from a group
        key = str(jid) + '.' + str(entry['submitted'])
        loc = [entry['node'], entry['index']]
        card = cards.get(tuple(loc))
        old = result.get(key, {})
        if old.get('until'):
            if old['loc'] == loc and now < old['until']:
                entry['until'] = old['until']
            old['last'] = now
            continue
        if (
            not card
            or entry['whole']
            or card['count'] < 1
            or card['count'] > 2
            or card['used'] + entry['width'] <= card['capacity']
            or card['retry_until'] > now
            or card['modes'] != {1}
        ):
            result.pop(key, None)
            continue
        since = (
            old.get('since', now) if old.get('loc') == loc and 0 <= now - old['last'] <= 40 else now
        )
        result[key] = dict(loc=loc, last=now, since=since)
        if now - since >= 300 and now - entry['submitted'] >= 7500:
            result[key]['until'] = entry['until'] = now + 1200
    return result


def footprint(live, allocations, *, running_shares=None):
    """Count all allocated devices; only a running share can enable reuse."""
    result = defaultdict(set)
    for loc, slot in allocations.items():
        for row in slot.get('user_jobs', []):
            job = live.get(str(row['id']), {})
            account = job.get('acct')
            if account == 'lab':
                account = job.get('owner_account')
            if not account or account == 'lab':
                continue
            result[account].add(loc)
            if (running_shares is not None and job.get('st') == 'R'
                    and job.get('node') == loc[0] and row.get('shards', 0) > 0
                    and not row.get('exclusive') and not slot.get('exclusive')
                    and not slot.get('hold_jids')):
                running_shares.setdefault(account, set()).add(loc)
    return result


def reservation_candidates(jobs, cards, used, running_shares=None):
    # A missing node key is unrestricted. An empty tuple forbids this node.
    # Use GRES indices, not physical device numbers (ordering can differ).
    idle = sum(c['count'] == 0 and c['used'] == 0 and not c['retry_until'] for c in cards.values())
    for row in jobs:
        account = row.get('quota_account', row.get('billing_owner'))
        occupied = used.get(account, ())
        capped = idle < 2 and len(occupied) >= 4
        limits = {}
        for n in row['nodes']:
            if not capped and sum(k[0] == n for k in occupied) < 3:
                continue
            shared = (running_shares or {}).get(account, ())
            limits[n] = tuple(sorted(i for node, i in occupied
                                     if node == n and (node, i) in shared and (node, i) in cards
                                     and 0 < row.get('width', 0) < cards[node, i]['capacity']
                                     and cards[node, i]['used'] > 0))
        nodes = [n for n in row['nodes']
                 if n not in limits or len(limits[n]) >= row.get('gpus', 1)]
        yield dict(row, nodes=nodes, reuse_only=limits)


def placement(now, jobs, cards, groups, aged, live, allocations, forecasts, fit):
    """Build per-device candidates. Only the native plugin can grant a placement."""
    reserved = defaultdict(int)
    for entry in aged.values():
        for idx in entry.get('indices', [entry['index']]):
            reserved[entry['node'], idx] += entry['width']
    protected = set()
    for node, first in groups.items():
        for g in [first] + first.get('others', []):
            if g['phase'] == 2:
                protected.update((node, i) for i in g['indices'])
    pairs, fill = [], []
    for j in jobs:
        count = j.get('gpus', 1)
        if count < 2 or not j['width']:
            continue
        width = j['width']
        if not width:
            continue
        for n in j['nodes']:
            choices = []
            for (node, i), c in cards.items():
                if (
                    node != n
                    or (n in j.get('reuse_only', {}) and i not in j['reuse_only'][n])
                    or c['retry_until'] > now
                    or c['modes'] - {2}
                    or width >= c['capacity']
                ):
                    continue
                if (node, i) in protected and j['id'] not in [
                    x['id']
                    for x in [groups[node]] + groups[node].get('others', [])
                    if i in x['indices']
                ]:
                    continue
                free = c['capacity'] - c['used'] - reserved[node, i]
                own = aged.get(j['id'], {})
                if own.get('node') == node and i in own.get('indices', ()):
                    free += own['width']
                if free >= width and fit(n, width, 4, False, now, index=i) > 0:
                    choices.append((c['count'], -free, c['physical']))
            chosen = sorted(choices)[:count]
            pairs.append(
                dict(
                    job=j['id'],
                    node=n,
                    each=width,
                    count=count,
                    physical=[v[2] for v in chosen] if len({v[2] for v in chosen}) == count else [],
                )
            )
    for n, first in groups.items():
        for g in [first] + first.get('others', []):
            if g['phase'] != 2 or len(g['indices']) < 2 or g.get('protected_until', 0) > now:
                continue
            times, anchors = {}, {}
            for i in g['indices']:
                ends = []
                for x in allocations.get((n, i), {}).get('user_jobs', []):
                    jid = str(x['id'])
                    f = forecasts.get(jid, {})
                    if (
                        f.get('node') != n
                        or f.get('start') != live.get(jid, {}).get('start')
                        or f.get('low_confidence', True)
                        or f.get('capped')
                        or f.get('paused')
                        or f.get('eta', 0) <= now
                    ):
                        break
                    if live[jid].get('st') != 'R' or live[jid].get('node') != n:
                        break
                    ends.append(f['eta'])
                    if f['eta'] > anchors.get(i,(0,))[0]:
                        anchors[i]=(f['eta'],jid,f['start'])
                else:
                    times[i] = max(ends, default=now)
            if len(times) != len(g['indices']):
                continue
            if not anchors:
                continue
            anchor=max(anchors,key=lambda i:anchors[i][0])
            latest,blocker,started=anchors[anchor]
            if latest-now>86400:
                continue
            cutoff=latest-max(300,(latest-now)//5)
            for i, end in times.items():
                c = cards[n, i]
                if (c['retry_until']>now or c['used'] or c['count'] or i==anchor
                        or reserved[n,i] or end>now):
                    continue
                room=cutoff-now-690
                for j in sorted(jobs,key=lambda x:(-x['priority'],x['start'],int(x['id']))):
                    if (
                        n in j['nodes']
                        and n not in j.get('reuse_only', {})  # backfill requires an empty GPU
                        and j['priority'] and j.get('gpus',1)==1
                        and j['reason'] in ('Resources','Priority','None')
                        and live.get(j['id'],{}).get('auto') and 0 < (j['limit'] or 0) < room
                        and 0 < j['width'] < c['capacity']
                        and 'LAB_MPS=1;' in j['tag']
                    ):
                        fill.append(
                            dict(
                                owner=g['id'],
                                node=n,
                                card=c['physical'],
                                candidate=j['id'],
                                earliest=end,
                                cutoff=cutoff, owner_submit=g['submitted'],
                                mask=sum(1<<idx for idx in g['indices']),index=i,anchor=anchor,
                                blocker=blocker,started=started,submit=j['start'],width=j['width'],
                                budget=room,
                            )
                        )
                        break
    return dict(ts=now, multi=pairs, backfill=fill)


def directives(report, node):
    lines=[f"v1 {report['ts']}"]
    for r in report['backfill']:
        if r['node'] == node:
            fields=('owner','owner_submit','mask','index','candidate','submit','width',
                    'blocker','started','anchor','cutoff')
            lines.append(' '.join(str(int(r[k])) for k in fields))
    return '\n'.join(lines)+'\n'


def replay_history(previous, replay):
    """Sample once per minute per controller, bound history independently of queue size."""
    now = replay['ts']
    rows = [x for x in previous.get('minutes', []) if 0 <= now - x['ts'] < 86400]
    if rows and rows[-1]['ts'] // 60 == now // 60:
        rows.pop()
    rows.append(
        dict(
            ts=now,
            multi=len(replay['multi']),
            feasible=sum(bool(r['physical']) for r in replay['multi']),
            backfills=len(replay['backfill']),
        )
    )
    return dict(minutes=rows[-1440:])
