"""Read-only business KPIs. Run with read permission on controller, no user names / job contents."""

import json, sqlite3, datetime, collections
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lab_billing_identity as billing_id

base = Path('/var/lib/lab-billing')
db = sqlite3.connect('file:' + str(base / 'usage.db') + '?mode=ro', uri=True, timeout=4)
db.row_factory = sqlite3.Row
db.execute('BEGIN')
b = json.loads((base / 'baseline.json').read_text())
s = json.loads(db.execute('select data from state where id=1').fetchone()[0])
start = b['ts']
stop = min(start + 86400, s['ts'])


def wall(t):
    return str(datetime.datetime.fromtimestamp(t, datetime.timezone(datetime.timedelta(hours=8))))


def totals(rows):
    return {
        k: round(
            sum(
                (r.get('native_base', r['base']) if k in ('before', 'actual') else r['base'])
                * r.get(k, 1.0)
                / 100
                for r in rows
            ),
            5,
        )
        for k in ('raw', 'before', 'factor', 'actual')
    }


def summary():
    rows = [r for r in b['jobs'].values() if not r['hold']]
    print('window', wall(start), wall(stop), 'latest', wall(s['ts']))
    print('baseline rates: raw, previous QoS, new ledger, new QoS', totals(rows))
    print('baseline normal users (non-hold)', len({r['account'] for r in rows if r['qos'] == 'normal'}))
    print(
        'initial job comparison',
        [(r['job'], r['base'], r['before'], r['factor'], r['actual']) for r in rows],
    )
    print('current rates', totals([r for r in s['jobs'].values() if not r['hold']]))
    print('integrity', db.execute('pragma quick_check').fetchone()[0])
    stats = db.execute(
        'select count(*),sum(valid),max(dt),sum(case when valid then dt else 0 end) from samples where t between ? and ?',
        (start, stop),
    ).fetchone()
    print('samples/valid/max_gap_sec/valid_sec', list(stats))
    pools = collections.defaultdict(collections.Counter)
    for r in db.execute(
        'select dt,pools from samples where t between ? and ? and valid=1', (start, stop)
    ):
        for k, v in json.loads(r['pools']).items():
            pools[k][str(v['factor']) if v['active'] else 'unavailable'] += r['dt']
    print('pool sample seconds', dict(pools))
    print('by category: rows, jobs, base hours, ledger hours, QoS hours, sum absolute gap')
    cats = collections.defaultdict(lambda: [0, set(), 0, 0, 0, 0])
    valid = collections.Counter()
    byuser = collections.defaultdict(float)
    for r in db.execute('select * from priced_spans where t>? and t-dt<?', (start, stop)):
        sec = min(stop, r['t']) - max(start, r['t'] - r['dt'])
        if sec <= 0:
            continue
        valid[r['quality']] += sec
        if r['quality'] == 'unpriced':
            continue
        basehr = r['base'] * sec / 360000
        nativehr = r['native_base'] * sec / 360000
        if r['hold']:
            keys = ['protection']
        else:
            keys = [
                'regular',
                'personal' if r['qos'] == 'q_' + r['account'][2:] else 'normal',
                r['node'],
                'MPS' if r['mps'] else 'nonMPS',
                'multi_account' if r['users'] > 1 else 'single_account',
            ]
            if r['start'] >= start:
                keys.append('new_' + ('normal' if r['qos'] == 'normal' else 'personal'))
            byuser[billing_id.canonical(r['account'])] += nativehr * r['actual'] - basehr * r['factor']
        if not r['hold']:
            keys.append('after_repricing' if r['t'] > s.get('repriced', stop) else 'before_repricing')
        for k in keys:
            z = cats[k]
            z[0] += 1
            z[1].add((r['j'], r['start']))
            z[2] += basehr
            z[3] += basehr * r['factor']
            z[4] += nativehr * r['actual']
            z[5] += abs(nativehr * r['actual'] - basehr * r['factor'])
    for k, z in sorted(cats.items()):
        print(k, z[0], len(z[1]), *[round(x, 6) for x in z[2:]])
    print(
        'quality_job_seconds',
        dict(valid),
        'account_abs_delta',
        round(sum(map(abs, byuser.values())), 6),
        'last_errors',
        s['errors'],
    )
    print('new samples missing metadata', len(s['missing']))
    print('unresolved intervals', len(s.get('unresolved', [])))


if __name__ == '__main__':
    summary()
