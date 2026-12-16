"""Read one authorized run directory offline. No recursive discovery or scheduler writes."""

import json
import os
import re
import stat
from collections import defaultdict
from pathlib import Path

CONFIG = {
    'manifest.json',
    'run_manifest.json',
    'config.json',
    'plan.json',
    'args.json',
    'params.json',
}
UNIT = re.compile(
    r'(?:(global|current|completed|training|train|[a-z0-9]+)_)?(steps?|updates?|iterations?|iters?|epochs?|frames?|timesteps?|episodes?)$'
)
CLOCK = {
    'elapsed_seconds',
    'elapsed_s',
    'wall_seconds',
    'wall_time',
    'timestamp',
    'elapsed_time',
    'time_elapsed',
}
ETA = {
    'eta': 1,
    'eta_s': 1,
    'eta_seconds': 1,
    'eta_hours': 3600,
    'remaining_seconds': 1,
    'eta_minutes': 60,
}
LIMIT = 2500000


def fields(obj, path=()):
    if len(path) > 10:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            key = key.lower().replace('-', '_').split('/')[-1]
            if key in {
                'validation',
                'eval',
                'test',
                'optimizer',
                'replay',
                'timing',
                'config_history',
            } or key.endswith('_timing'):
                continue
            yield from fields(value, path + (key,))
    elif isinstance(obj, list):
        for item in obj:
            yield from fields(item, path)
    elif path and type(obj) in (float, int) and 0 <= obj < 10**13:
        yield path, obj


def records(data):
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        for line in data.splitlines():
            if line.lstrip().startswith(b'{'):
                try:
                    yield json.loads(line)
                except (ValueError, RecursionError):
                    continue
    else:
        yield from doc if isinstance(doc, list) else [doc]


def unit_name(s):
    return re.sub('^iter$', 'iteration', s.rstrip('s'))


def source_id(obj):
    if isinstance(obj, dict):
        return str(obj.get('run_id') or '')
    return ''


def get_goals(files):
    goals = defaultdict(set)
    ids = set()
    for path, data in files:
        if path.name not in CONFIG:
            continue
        for obj in records(data):
            if source_id(obj):
                ids.add(source_id(obj))
            for keys, n in fields(obj):
                if n <= 1 or int(n) != n:
                    continue
                name = re.sub('^(?:max|num|total|target|planned)_', '', keys[-1])
                m = UNIT.fullmatch(name)
                if not m or m[1] in ('current', 'completed', 'global'):
                    continue
                phase = m[1] or ''
                if phase in ('train', 'training'):
                    phase = ''
                if (
                    not phase
                    and len(keys) > 1
                    and keys[-2]
                    not in (
                        'config',
                        'training',
                        'train',
                        'args',
                        'trainer',
                        'params',
                        'plan',
                        'limits',
                        'schedule',
                    )
                ):
                    phase = keys[-2]
                goals[phase, unit_name(m[2])].add(int(n))
    return ids, goals


def analyze_run(files):
    """One directory of (Path, bytes) entries. Never pool targets across sibling runs."""
    files = list(files)
    if len({p.parent for p, _ in files}) != 1:
        return []
    ids, goals = get_goals(files)
    if len(ids) > 1:
        return []
    results = []
    for path, data in files:
        if path.name in CONFIG or path.suffix not in (
            '.json',
            '.jsonl',
            '.ndjson',
            '.log',
        ):
            continue
        phase = re.split(r'[._-]', path.name)[0]
        traces = defaultdict(list)
        seen_ids = set(ids)
        for obj in records(data):
            if source_id(obj):
                seen_ids.add(source_id(obj))
            vals = dict(fields(obj))
            clocks = [x for k, x in vals.items() if k[-1] in CLOCK]
            etas = [x * ETA[k[-1]] for k, x in vals.items() if k[-1] in ETA and x > 0]
            for keys, n in vals.items():
                m = UNIT.fullmatch(keys[-1])
                if (
                    not m
                    or int(n) != n
                    or m[1]
                    not in (
                        None,
                        'train',
                        'training',
                        'current',
                        'completed',
                        'global',
                        phase,
                    )
                ):
                    continue
                traces[keys, unit_name(m[2])].append(
                    (
                        int(n),
                        clocks[0] if len(clocks) == 1 else None,
                        etas[0] if len(etas) == 1 else None,
                    )
                )
        if len(seen_ids) > 1:
            continue
        for (keys, unit), points in traces.items():
            targets = (
                goals.get((phase, unit))
                or goals.get((keys[-2] if len(keys) > 1 else '', unit))
                or goals.get(('', unit), set())
            )
            if len(targets) != 1:
                continue
            total = next(iter(targets))
            last = None
            timed = False
            direct = False
            rising = False
            for n, t, eta in points:
                if last and (
                    n < last[0]
                    or (t is not None and last[1] is not None and t < last[1])
                ):
                    rising = timed = direct = False
                    last = None
                if last and n > last[0]:
                    rising = True
                    if (
                        t is not None
                        and last[1] is not None
                        and t > last[1]
                        and n < total
                    ):
                        timed = True
                if eta and 0 < n < total:
                    direct = True
                last = n, t
            if rising and last[0] <= total:
                results.append(
                    dict(
                        current=last[0],
                        total=total,
                        unit=unit,
                        can_estimate=direct or timed,
                        direct=direct,
                    )
                )
    return results


def read_run(folder):
    for path in folder.iterdir():
        if path.name not in CONFIG and not re.search(
            r'(metrics|progress|history|state|training|train)\.(jsonl?|ndjson|log)$',
            path.name,
        ):
            continue
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != (st.st_dev, st.st_ino):
                    continue
                yield path, os.pread(fd, LIMIT, max(0, info.st_size - LIMIT))
            finally:
                os.close(fd)
        except OSError:
            continue


if __name__ == '__main__':
    import argparse

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('run', type=Path)
    print(json.dumps(analyze_run(read_run(cli.parse_args().run))))
