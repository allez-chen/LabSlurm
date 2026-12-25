"""Per-device GPM windows from one dmon stream. Missing counters are unknown."""

import json, time, subprocess, os, statistics, math
from pathlib import Path

OUT = Path('/run/lab-dram/latest.json')
METRICS = ('smutil', 'smocc', 'mmaact', 'dram')


def annotate(payload):
    try:
        data = json.loads(OUT.read_text())
    except (ValueError, OSError):
        return
    now = time.time()
    for g in payload['gpus']:
        item = data.get(str(g['index']))
        if item and -1 <= now - item['ts'] <= 12:
            g.update(
                dram_bw_pct=item['last'],
                dram_bw_mean=item['mean'],
                dram_bw_p95=item['p95'],
                dram_bw_n=item['n'],
            )
            if 'gpm' in item:
                g['gpm'] = item['gpm']


def samples(lines):
    # Drivers vary in the number of ordinary engine columns. Only consume
    # the named GPM columns. Never substitute ordinary 'sm' for 'smutil'.
    columns = {}
    for line in lines:
        parts = line.split()
        if parts[:2] == ['#', 'gpu']:
            columns = {name: i for i, name in enumerate(parts[1:])}
            continue
        if not parts or not parts[0].isdigit() or 'dram' not in columns:
            continue
        values = {}
        for name in METRICS:
            try:
                value = float(parts[columns[name]])
                if 0 <= value <= 100:
                    values[name] = value
            except (KeyError, IndexError, ValueError):
                pass
        if 'dram' in values:
            yield parts[0], values


def p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1]


def summary(series):
    values = [row['dram'] for _, row in series]
    item = dict(ts=series[-1][0], last=values[-1], mean=round(statistics.mean(values), 1),
                p95=p95(values), n=len(series))
    if (len(series) >= 45 and series[-1][0] - series[0][0] >= 50
            and all(0 < b[0] - a[0] <= 4 for a, b in zip(series, series[1:]))
            and all(all(k in v for k in METRICS) for _, v in series)):
        item['gpm'] = dict(ts=item['ts'], n=len(series), p95={
            k: p95([row[k] for _, row in series]) for k in METRICS})
    return item


def collect():
    history = {}
    last_write = -1
    with subprocess.Popen(
        ['/usr/bin/stdbuf', '-oL', '/usr/bin/nvidia-smi', 'dmon', '-s', 'u',
         '--gpm-metrics', '2,3,5,10'],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        for idx, values in samples(proc.stdout):
            now = time.time()
            history[idx] = [(t, x) for t, x in history.get(idx, []) if 0 <= now - t < 60] + [
                (now, values)
            ]
            if time.monotonic() - last_write < .8:
                continue
            last_write = time.monotonic()
            data = {i: summary(series) for i, series in history.items()
                    if 0 <= now - series[-1][0] <= 4}
            temp = OUT.with_suffix('.tmp')
            temp.write_text(json.dumps(data))
            os.replace(temp, OUT)
    raise RuntimeError('GPM sampler exited')


if __name__ == '__main__':
    collect()
