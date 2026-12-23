"""Presentation-only terminal rows. Never use stale accounting for policy or notifications."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path('/var/lib/lab-recent-cache')
FIELDS = ('j', 'owner', 'st', 'sub', 'start', 'end', 'elapsed', 'node', 'prior')


def store(rows, now, root):
    selected = sorted((x for x in rows if 0 < x['end'] <= now),
                      key=lambda x: (x['end'], int(x['j'])), reverse=True)[:512]
    if not selected:
        return
    data = dict(ts=now, rows=[{key: row[key] for key in FIELDS} for row in selected])
    with tempfile.NamedTemporaryFile(dir=root, delete=False, mode='w') as f:
        json.dump(data, f, separators=(',', ':'))
    os.replace(f.name, root / 'recent.json')


def load(now, terminal, root=ROOT):
    try:
        data = json.loads((root / 'recent.json').read_bytes())
        if not 0 <= now - int(data['ts']) <= 86400 or not 0 < len(data['rows']) <= 512:
            return None
        rows = {}
        for x in data['rows']:
            if (set(x) != set(FIELDS) or not x['j'].isdigit() or x['st'] not in terminal
                    or not all(isinstance(x[k], str) for k in ('node','owner'))
                    or not all(type(x[k]) is int and x[k] >= 0 for k in
                               ('sub','start','end','elapsed','prior')) or not 0 < x['end'] <= data['ts']):
                return None
            rows[x['j']] = x
        return dict(ts=data['ts'], rows=rows, events={})
    except (ValueError, KeyError, OSError, TypeError, AttributeError, OverflowError):
        return None


def query(cmd, timeout):
    return subprocess.check_output(cmd, timeout=timeout, text=True)


def refresh():
    sys.path.insert(0, '/opt/lab-slurm/bin')
    import lab_billing_identity
    import lab_job_events as je
    import lab_notice_jobs
    api = dict(je=je, billing_id=lab_billing_identity, run_cmd=query,
               SLURM_BIN='/opt/lab-slurm/25.11.9/bin')
    snap = lab_notice_jobs.snapshot(api)
    if not snap['error']:
        store((r for r in snap['rows'].values() if r['st'] in je.TERMINAL), int(time.time()), ROOT)


if __name__ == '__main__':
    refresh()
