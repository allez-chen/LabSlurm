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
    # Compare the conservative sum of solo-equivalent rates. Do not reject
    # a measured gain just because one participant progresses more slowly.
    if not math.isfinite(pred['gain']) or pred['gain'] < 0.05:
        return -1
    if pred['gain'] >= 0.15:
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
    state['feedback'] = feedback(now, state, ready, past)
    signals, evidence = defaultdict(dict), defaultdict(int)
    # Every prediction needs repeated solo baselines for the incumbent
    # and incoming keys from the SAME source. Skip impossible comparisons
    # before expanding the pending-job x GPU product.
    solos = {key for source in (rates, past) for (key, group), values in source.items()
             if group == (key,) and len(values) >= 2}
    ready = {slot: row for slot, row in ready.items()
             if all(k in solos for k in row[1]) or all(k in solos for k in row[2])}
    predictions = {}

    def cached(source, peers, incoming):
        marker = (id(source), tuple(peers), incoming)
        if marker not in predictions:
            predictions[marker] = predict(source, peers, incoming)
        return predictions[marker]
    for j, v in live.items():
        if not ready:
            break
        if v['st'] != 'PD' or not v['auto'] or v['mps'] != 1 or not v['submitted']:
            continue
        for (n, idx), (ids, keys, profiles) in ready.items():
            if not 0 <= idx < 32 or n not in v.get('eff_candidates', v.get('candidates', [])):
                continue
            key = auto.record_key(v['key'], n, 1)
            pred = cached(rates, keys, key) if key in solos else None
            source = 'progress'
            if not pred and key in solos:
                pred = cached(past, keys, key)
                source = 'duration'
            if not pred:
                family = auto.record_key(v['perf'], n, 1)
                if family not in solos:
                    continue
                pred = cached(past, profiles, family)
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
    state.update(ts=now, hints=len(signals), sources=dict(evidence),
                 solo_profiles=len(solos), cards_with_baselines=len(ready))
    return signals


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


def footprint(live, allocations):
    result = defaultdict(set)
    for loc, slot in allocations.items():
        for row in slot.get('user_jobs', []):
            account = live.get(str(row['id']), {}).get('acct')
            if account == 'lab':
                account = live.get(str(row['id']), {}).get('owner_account')
            if account and account != 'lab':
                result[account].add(loc)
    return result


def reservation_candidates(jobs, cards, used):
    # Only the native plugin grants resources. Mirror the account limits
    # here so a blocked head doesn't displace a usable reservation.
    idle = sum(c['count'] == 0 and c['used'] == 0 and not c['retry_until'] for c in cards.values())
    for row in jobs:
        occupied = used.get(row.get('billing_owner'), ())
        if idle < 2 and len(occupied) >= 4:
            yield dict(row, nodes=[])
        else:
            yield dict(row, nodes=[n for n in row['nodes'] if sum(k[0] == n for k in occupied) < 3])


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
            if g['phase'] != 2 or len(g['indices']) < 2:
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


def feedback(now, state, ready, past):
    """Use only synchronized rates with independent solo evidence. No job actions."""
    old = state.get('feedback', {})
    result = {k: v for k, v in old.items() if now < v.get('until', 0) <= now + 900}
    records = state['rates']
    for (node, idx), (ids, keys, _) in ready.items():
        tag = node + '/' + str(idx)
        if len(ids) != 2 or tag in result:
            continue
        card = state['cards'][tag]
        group = ','.join(sorted(keys))
        ratios = []
        for (j, start), key in zip(card['ids'], keys):
            sample = records.get(f'{j}.{start}:{group}')
            solo = records.get(f'{j}.{start}:{key}')
            if not sample or sample[0] != now or now - card['since'] < 390:
                break
            if solo and solo[0] < card['since']:
                base = solo[3]
            else:
                durations = past.get((key, (key,)), [])[-16:]
                if len(durations) < 2 or not 0 < min(durations) or max(durations) > 1.25 * min(durations):
                    break
                base = 1 / median(durations)
            if base <= 0 or not math.isfinite(base):
                break
            ratios.append(sample[3] / base)
        if len(ratios) < 2:
            continue
        last = old.get(tag, {})
        if last.get('since') != card['since']:
            last = {}
        if now - last.get('ts', 0) < 360 and last:
            result[tag] = last
            continue
        value = sum(ratios)
        bad = last.get('bad', 0) + 1 if value < .95 else 0
        result[tag] = dict(ts=now, since=card['since'], throughput=round(value, 4),
                           bad=bad, until=now + 900 if bad >= 2 else 0)
    return result


def surplus(now, jobs, live, cards, used, protected, fit):
    """At most one short-job decision per node and account per snapshot."""
    idle = sum(not c['used'] and not c['count'] and not c['retry_until'] for c in cards.values())
    demand = set(protected)
    offers = []
    for row in sorted(jobs, key=lambda r: (-r['priority'], r['start'], int(r['id']))):
        if not row['priority']:
            continue
        j = row['id']
        entry = live.get(j, {})
        account = entry.get('owner_account') if entry.get('acct') == 'lab' else entry.get('acct')
        locations = used.get(account, ())
        width = row['width']
        for loc, card in cards.items():
            n, i = loc
            if n not in row['nodes'] or card['retry_until'] > now or loc in demand:
                continue
            blocked = (len(locations) >= 4 and idle < 2) or sum(k[0] == n for k in locations) >= 3
            if not blocked:
                # Include multi-card, whole and mixed-mode demand conservatively.
                if (width or card['capacity']) <= card['capacity'] - card['used']:
                    demand.add(loc)
                continue
            if (row['reason'] not in ('Resources','NodeResources','Priority','None')
                    or not account or account != entry.get('acct') or not account.startswith('u_')
                    or entry.get('st') != 'PD' or entry.get('submitted') != row['start']
                    or not entry.get('auto') or entry.get('mps') != 1 or not entry.get('key')
                    or row['gpus'] != 1 or not 0 < (row['limit'] or 0) <= 5400
                    or not 0 < width < card['capacity'] or card['count'] >= 3
                    or card['modes'] - {1} or width + card['used'] > card['capacity']
                    or not card.get('clean') or fit(n, width, 4, True, now, index=i) < 1):
                continue
            offers.append((loc, j, account, row['start'], width, card['sig'], entry['key']))
    picks, owners = {}, set()
    for loc, j, acct, submit, width, sig, key in offers:
        n, i = loc
        if loc in demand or acct in owners or n in picks:
            continue
        owners.add(acct)
        picks[n] = f'v1 {now} {j} {submit} {i} {width} {sig} {acct} {key}\n'
    return picks
