"""GPM DRAM bandwidth, physical nvidia-smi indices. Never block GPU probes."""

import json, time, subprocess, os, statistics, math
from pathlib import Path

OUT = Path('/run/lab-dram/latest.json')


def annotate(payload):
    try:
        data = json.loads(OUT.read_text())
    except (ValueError, OSError):
        return
    for g in payload['gpus']:
        item = data.get(str(g['index']))
        if item and -1 <= time.time() - item['ts'] <= 12:
            g.update(
                dram_bw_pct=item['last'],
                dram_bw_mean=item['mean'],
                dram_bw_p95=item['p95'],
                dram_bw_n=item['n'],
            )


def collect():
    history = {}
    last_write = -1
    with subprocess.Popen(
        ['/usr/bin/stdbuf', '-oL', '/usr/bin/nvidia-smi', 'dmon', '-s', 'u', '--gpm-metrics', '10'],
        stdout=subprocess.PIPE,
        text=True,
    ) as proc:
        for line in proc.stdout:
            parts = line.split()
            if len(parts) != 8 or not parts[0].isdigit():
                continue
            try:
                value = float(parts[-1])
            except ValueError:
                continue
            if not 0 <= value <= 100:
                continue
            now = time.time()
            idx = parts[0]
            history[idx] = [(t, x) for t, x in history.get(idx, []) if 0 <= now - t < 60] + [
                (now, value)
            ]
            # dmon emits one line per card. Publish a single snapshot per sweep.
            if time.monotonic() - last_write < .8:
                continue
            last_write = time.monotonic()
            data = {}
            for i, series in history.items():
                v = sorted(x for t, x in series)
                data[i] = dict(
                    ts=series[-1][0],
                    last=series[-1][1],
                    mean=round(statistics.mean(v), 1),
                    p95=v[math.ceil(0.95 * len(v)) - 1],
                    n=len(v),
                )
            temp = OUT.with_suffix('.tmp')
            temp.write_text(json.dumps(data))
            os.replace(temp, OUT)
    raise RuntimeError('GPM sampler exited')


if __name__ == '__main__':
    collect()
