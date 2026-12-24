"""Private Xid 31 evidence. Correlations are diagnostic only, never a scheduling penalty."""

from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re

WINDOW = 30
RETENTION = 30 * 86400
LIMIT = 4096
ROLE = re.compile(r'xid_(fatal|impact|pid|peer):31')
TAG = re.compile(r'x31:(fatal|impact|pid|peer):([a-f0-9]{16}):([a-f0-9]{16})')


def token(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def tag(uuid, micros, role):
    # A common event ID even when multiple GPUs fail within one second.
    return f'x31:{role}:{token(uuid)}:{token(f"{uuid}/{micros}")}'


def groups(events, nodes):
    """Join only kernel/MPS roles from the authenticated node feed."""
    grouped = defaultdict(lambda: defaultdict(set))
    for job, signals in events.items():
        if not re.fullmatch('[1-9][0-9]{0,8}', str(job)):
            continue
        tags = defaultdict(set)
        for node, at, kind in signals:
            m = TAG.fullmatch(kind)
            if m:
                tags[node, at, m[1]].add((m[2], m[3]))
        for node, at, kind in signals:
            m = ROLE.fullmatch(kind)
            if node not in nodes or not m:
                continue
            role = m[1]
            # Legacy feeds do not have a card ID. Never infer a physical
            # association between those jobs from timestamps alone.
            for card, event in tags.get((node, at, role), {('', '')}):
                grouped[node, at, card, event][role].add(str(job))
    return grouped


def impact_proofs(events, nodes):
    """A bare peer observation or a correlated historical pattern is not a proof."""
    proof = set()
    for (node, at, card, event), roles in groups(events, nodes).items():
        if not card or not event or len(roles['fatal']) != 1:
            continue
        for job in roles['impact'] - roles['fatal']:
            # Veto a conflicting direct fault, host OOM, cancellation, or
            # unrelated terminal diagnosis near the same failure.
            for src, when, kind in events[job]:
                if not at - WINDOW <= when <= at + WINDOW + 3:
                    continue
                if kind in ('scancel', 'lab-cancel', 'oom') or kind.startswith(
                    ('cli:', 'broker:', 'host_oom:', 'xid_pid:', 'xid_fatal:')
                ):
                    break
                if src == node and kind.startswith('diag:') and kind.rsplit(':', 1)[-1] not in (
                    'cuda_device', 'cuda_timeout', 'mps_service'
                ):
                    break
            else:
                proof.add(('impact31', job, node, at))
    return proof


def observations(rows, events, nodes):
    """Bind diagnostics to an exact run, never persist account, argv, PIDs or raw UUIDs."""
    attempts = defaultdict(list)
    for x in rows:
        if x and x['start']:
            attempts[str(x['j']), x['node']].append(x)
    for (node, at, card, event), roles in groups(events, nodes).items():
        for role, jobs in roles.items():
            for job in jobs:
                matches = [x for x in attempts[job, node]
                           if x['start'] <= at and (not x['end'] or at <= x['end'])]
                if len(matches) != 1:
                    continue
                x = matches[0]
                yield dict(node=node, at=at, card=card, event=event, job=job,
                           start=x['start'], role=role, profile=x.get('profile', ''),
                           family=x.get('family', ''), state=x['st'])


def merge(previous, new, now):
    index = {}
    for rows in (previous, new):
        for r in rows:
            if now - RETENTION <= r['at'] <= now:
                key = tuple(r[k] for k in ('node', 'at', 'event', 'job', 'start', 'role'))
                index[key] = r
    return [index[k] for k in sorted(index, key=lambda k: (k[1], k))[-LIMIT:]]


def report(rows, job=None):
    """Separate repeated first reports from repeated collateral exposure."""
    incidents = defaultdict(list)
    for r in rows:
        key = (r['node'], r['at'], r['event'] or 'unlinked-' + r['job'])
        incidents[key].append(r)
    chosen = [r for r in rows if not job or job == r['job']]
    related = {}
    for field in ('card', 'profile', 'family'):
        values = {r[field] for r in chosen if r[field]}
        buckets = defaultdict(list)
        for r in rows:
            if r[field] in values:
                buckets[r[field]].append(r)
        related[field] = []
        for identifier, items in sorted(buckets.items()):
            origins = [r for r in items if r['role'] == 'fatal']
            if len({(r['job'], r['start']) for r in items}) < 2:
                continue
            related[field].append(dict(
                key=identifier,
                jobs=sorted({r['job'] for r in items}, key=int),
                first_reports=sorted({r['job'] for r in origins}, key=int),
                impacted=sorted({r['job'] for r in items if r['role'] == 'impact'}, key=int),
                first_report_cards=sorted({r['card'] for r in origins if r['card']}),
                first_report_nodes=sorted({r['node'] for r in origins}),
            ))
    return dict(incidents=[items for items in incidents.values()
                           if not job or any(r['job'] == job for r in items)], related=related)


if __name__ == '__main__':
    import argparse
    import time
    cli = argparse.ArgumentParser(description='Read-only Xid 31 incident report. Roles do not assign blame.')
    cli.add_argument('--job', type=int)
    args = cli.parse_args()
    path = Path('/var/lib/lab-failure-credit/xid31.json')
    rows = json.loads(path.read_text()) if path.exists() else []
    print(json.dumps(report(merge(rows, [], int(time.time())), str(args.job) if args.job else None),
                     indent=2, ensure_ascii=False))
