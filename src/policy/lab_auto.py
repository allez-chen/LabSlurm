"""Auto v1. Public index contains only hashed workload IDs and bounded advice."""

import os, json, hashlib, math, re, shutil, stat, time, statistics as stats, zlib
from pathlib import Path

INDEX = Path('/run/lab-auto-index.json')


def fingerprint(owner, cmd, cwd, vram, cpus, kind, nomps, gpus=1):
    # Hash locally as the submitter. Never request privileged file reads.
    # Include the local repository version when available (no git subprocess).
    revision = ''
    for directory in (Path(cwd), *Path(cwd).parents):
        head = directory / '.git' / 'HEAD'
        if not head.is_file():
            continue
        try:
            revision = head.read_text().strip()
            if revision.startswith('ref: refs/'):
                ref = directory / '.git' / revision[5:]
                if ref.is_file():
                    revision = ref.read_text().strip()
        except OSError:
            pass
        break
    parts = [
        revision,
        owner,
        cwd,
        int(vram),
        int(cpus),
        kind,
        bool(nomps),
        os.getenv('CONDA_DEFAULT_ENV', ''),
        os.getenv('VIRTUAL_ENV', ''),
    ]
    if gpus != 1:
        parts.append(("gpus", gpus))
    skip = False
    for i, token in enumerate(cmd):
        if skip:
            skip = False
            if re.fullmatch('[0-9]+', token):
                continue
        if token in ('--seed', '--random_seed', '--random-seed'):
            skip = True
        token = re.sub(r'^(--(?:seed|random_seed|random-seed)=)[0-9]+$', r'\1#', token)
        parts.append(token)
        if i == 0:
            parts.append(shutil.which(token) or token)
        f = token.split('=', 1)[-1]
        if f.endswith(('.py', '.sh', '.yaml', '.yml', '.json', '.toml', '.cfg', '.ini')):
            try:
                p = Path(f)
                st = p.stat()
                if stat.S_ISREG(st.st_mode) and st.st_size <= 2**21:
                    with p.open('rb') as inp:
                        parts.append(hashlib.sha256(inp.read(2**21)).hexdigest())
                else:
                    parts.append([st.st_size, st.st_mtime_ns])
            except OSError:
                parts.append('missing')
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()[:32]


def load_index():
    try:
        d = json.loads(INDEX.read_text())
        if -5 <= time.time() - d['ts'] <= 180 and isinstance(d['rows'], dict):
            return d['rows']
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def record_key(key, node, mps):
    return key + '.' + node + '.' + str(int(mps))


COLD_GIB = 4
FLOOR_GIB = 2


def estimate(peak):
    return math.ceil(max(1.30 * peak, peak + 2, FLOOR_GIB))


def recommend(index, key, candidates, strict=False):
    rows = [index.get(record_key(key, n, m), {}) for n, m in candidates]
    ram = max([max(FLOOR_GIB, r.get('ram', COLD_GIB)) for r in rows] or [COLD_GIB])
    if strict:
        ram = max(12, ram)
    return 'auto', ram, len([r for r in rows if r.get('runs')])


def quant(v, p):
    return sorted(v)[max(0, math.ceil(len(v) * p) - 1)]


def summarize(runs):
    valid = [x for x in runs if x.get('ram_ok') and x.get('peak', 0) > 0]
    # A partial run can increase the safety estimate but must not lower it.
    ram = FLOOR_GIB if valid else COLD_GIB
    peak = max((x.get('peak', 0) for x in runs), default=0)
    if peak > 0:
        ram = max(ram, estimate(peak))
    for x in runs:
        if x.get('pressure'):
            ram = max(12, ram, math.ceil(x.get('req', 0) * 1.5))
    return dict(ram=ram, runs=len(valid))


def merge_advice(left, right):
    if not left:
        return right
    # Same jobs are observed by both controllers. Never add their counts.
    rows = dict(left['rows'])
    for key, b in right['rows'].items():
        a = rows.get(key)
        if a is None:
            rows[key] = b
            continue
        if key.startswith('cpu1.'):
            if right['ts'] > left['ts']:
                rows[key] = b
            continue
        rows[key] = dict(runs=max(a['runs'], b['runs']), ram=max(a['ram'], b['ram']))
    return dict(ts=max(left['ts'], right['ts']), rows=rows)


def signature(jobs):
    return zlib.crc32(','.join(sorted(map(str, jobs))).encode()) or 1


def predict(history, existing, incoming):
    """Predict throughput in solo-equivalent jobs/s (relative units).
    Use upper-tail duration for the larger group, lower-tail for the baseline.
    Require completed, repeated matched runs. Never extrapolate from watts.
    """
    if len(existing) not in (1, 2, 3) or not incoming:
        return None
    expanded = sorted(existing + [incoming])
    current = sorted(existing)

    def durations(key, group):
        x = history.get((key, tuple(group)), [])
        if len(x) < 2 or min(x) <= 0 or max(x) / min(x) > 1.25:
            return None
        return x

    before = []
    after = []
    inferred = False
    for i, key in enumerate(existing + [incoming]):
        base = durations(key, [key])
        if not base:
            return None
        solo = stats.median(base)
        if i < len(existing):
            baseline = durations(key, current)
            if not baseline:
                return None
            before.append(solo / min(baseline))
        measured = durations(key, expanded)
        if measured:
            after.append(solo / max(measured))
        elif len(existing) != 2:
            # A fourth job needs observed four-way performance, never extrapolation.
            return None
        else:
            # Sum conservative pair penalties with a 5% interaction margin.
            inferred = True
            peers = expanded.copy()
            peers.remove(key)
            delay = 1.05
            for peer in peers:
                times = durations(key, sorted([key, peer]))
                if not times:
                    return None
                delay += max(0, max(times) / min(base) - 1)
            after.append(1 / delay)
    gain = sum(after) / sum(before) - 1
    loss = max(1 - after[i] / before[i] for i in range(len(existing)))
    return {'gain': gain, 'loss': loss, 'allow': gain >= 0.05 and (not inferred or loss <= 0.20)}


def perf_key(account, name, cpus, gres, strict):
    """Performance only. Do not use for retry, billing, or memory sizing."""
    stem = re.sub(r'(?i)(?:[-_](?:(?:seed|run|s|r)[-_]?\d+|20\d{6}[-_]\d{6}))+\Z', '', name)
    if (
        len(stem) < 6
        or stem.lower() in ('lab-job', 'lab-train', 'training', 'default', 'experiment', 'python')
        or not re.fullmatch(r'[\w.-]+', stem)
    ):
        stem = strict
    return 'p2-' + hashlib.sha256(json.dumps([account, stem, cpus, gres]).encode()).hexdigest()[:32]
