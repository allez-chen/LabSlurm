"""GPM DRAM bandwidth, physical nvidia-smi indices. Never block GPU probes."""

import json, time, subprocess, os, statistics, math, select
from pathlib import Path

OUT = Path('/run/lab-dram/latest.json')


def annotate(payload):
    try:
        data = json.loads(OUT.read_text())
    except (ValueError, OSError):
        return
    payload['dram_missing'] = data.get('missing', [])
    for g in payload['gpus']:
        for key in ('dram_bw_pct', 'dram_bw_mean', 'dram_bw_p95', 'dram_bw_n'):
            g.pop(key, None)
        item = data.get(str(g['index']))
        if item and -1 <= time.time() - item['ts'] <= 12:
            g.update(
                dram_bw_pct=item['last'],
                dram_bw_mean=item['mean'],
                dram_bw_p95=item['p95'],
                dram_bw_n=item['n'],
            )


class Sweep:
    """Publish complete rounds immediately, incomplete rounds once after a bounded wait."""
    def __init__(self, indices, output):
        self.indices = set(indices)
        if not self.indices or not all(i.isdigit() for i in self.indices):
            raise ValueError('invalid GPU inventory')
        self.output = output
        self.history = {i: [] for i in self.indices}
        self.rows = {}
        self.deadline = None

    def flush(self, now):
        if self.deadline is None:
            return
        data = {'missing': sorted(self.indices - self.rows.keys(), key=int)}
        for idx, value in self.rows.items():
            history = [(t, x) for t, x in self.history[idx] if 0 <= now-t < 60]
            history.append((now, value))
            self.history[idx] = history
            v = sorted(x for _, x in history)
            data[idx] = dict(ts=now, last=value, mean=round(statistics.mean(v), 1),
                             p95=v[math.ceil(.95*len(v))-1], n=len(v))
        self.output(data)
        self.rows = {}
        self.deadline = None

    def feed(self, line, now, clock):
        parts = line.split()
        if len(parts) != 8 or parts[0] not in self.indices:
            return
        idx = parts[0]
        if idx in self.rows or (self.deadline is not None and clock >= self.deadline):
            self.flush(now)
        if self.deadline is None:
            self.deadline = clock + .75
        try:
            value = float(parts[-1])
        except ValueError:
            return
        if 0 <= value <= 100:
            self.rows[idx] = value
        if self.rows.keys() == self.indices:
            self.flush(now)


def publish(data):
    temp = OUT.with_suffix('.tmp')
    temp.write_text(json.dumps(data))
    os.replace(temp, OUT)


def collect():
    indices = subprocess.check_output(
        ['/usr/bin/nvidia-smi', '--query-gpu=index', '--format=csv,noheader,nounits'],
        text=True, timeout=8).split()
    sweep = Sweep(indices, publish)
    with subprocess.Popen(
        ['/usr/bin/stdbuf', '-oL', '/usr/bin/nvidia-smi', 'dmon', '-s', 'u', '--gpm-metrics', '10'],
        stdout=subprocess.PIPE, bufsize=0,
    ) as proc:
        tail = b''
        try:
            while True:
                delay = 5 if sweep.deadline is None else max(0, sweep.deadline-time.monotonic())
                if not select.select([proc.stdout], [], [], delay)[0]:
                    if sweep.deadline is None:
                        raise RuntimeError('GPM sampler stalled')
                    sweep.flush(time.time())
                    continue
                chunk = os.read(proc.stdout.fileno(), 16384)
                if not chunk:
                    raise RuntimeError('GPM sampler exited')
                *lines, tail = (tail + chunk).split(b'\n')
                if len(tail) > 16384:
                    raise ValueError('invalid dmon line')
                for line in lines:
                    sweep.feed(line.decode('ascii', 'replace'), time.time(), time.monotonic())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == '__main__':
    collect()
