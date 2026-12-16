"""Optional one-shot shadow sampler. No paths from the submitter or raw logs on disk."""

import datetime
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time

PAIR = re.compile(
    rb'\b(iteration|iter|epoch|update|step|timestep|frame)s?\b[ :#=\[\t]{0,12}(\d{1,14})\s*(?:/|of)\s*(\d{1,14})\b',
    re.I,
)
IGNORE = re.compile(
    rb'validation|evaluating|download|checkpoint shard|loading data|\btest\b', re.I
)
ROOT = Path('/run/lab-eta-probe')
BIN = '/opt/lab-slurm/bin'
LIMIT = 131072


def extract(data):
    traces = {}
    for line in data.replace(b'\r', b'\n').splitlines():
        if len(line) > 16384 or IGNORE.search(line):
            continue
        for unit, i, n in PAIR.findall(line):
            if 0 < int(i) <= int(n) and int(n) > 1:
                key = unit.lower().decode()
                traces.setdefault('iteration' if key == 'iter' else key, []).append(
                    (int(i), int(n))
                )
    if len(traces) != 1:
        return None
    unit, points = next(iter(traces.items()))
    if any(x[1] != y[1] or x[0] > y[0] for x, y in zip(points, points[1:])):
        return None
    return [unit, *points[-1]]


def trusted_jobs(node):
    import lab_route

    bindings = json.loads(lab_route.BINDINGS.read_text())['users']
    result = {}
    raw = subprocess.check_output(
        [
            '/opt/lab-slurm/25.11.9/bin/squeue',
            '-h',
            '-w',
            node,
            '-t',
            'R',
            '-o',
            '%i|%S|%u|%k',
        ],
        timeout=5,
        text=True,
    )
    for line in raw.splitlines():
        try:
            job, start, user, tag = line.split('|', 3)
            m = re.match(r'LAB_OWNER=([a-zA-Z0-9._-]+);', tag)
            if not job.isdigit() or user != '_labdispatch' or not m:
                continue
            owner = m[1]
            login = bindings.get(owner, {}).get(node, {}).get('user', owner)
            uid = pwd.getpwnam(login).pw_uid
            if lab_route.resolve(node, login, uid)[0] != owner:
                continue
            result[job] = (
                int(datetime.datetime.fromisoformat(start).timestamp()),
                uid,
                owner,
            )
        except (KeyError, ValueError, OverflowError):
            continue
    return result


def owned_directory(path, owner, job):
    parts = path.parts
    return (
        parts[:2] in (('/', 'shared'), ('/', 'shared_pools'))
        and ('users', '.access', owner, 'files') in [parts[i : i + 4] for i in (2, 3)]
        and job in parts[6:-1]
        and '..' not in parts
    )


def structured(dest, data, st, start, uid, mps_uid, job):
    # Only read a bounded manifest for this exact output under a verified job directory.
    from progress_audit import analyze_run

    parent = os.open(dest.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(
            st, os.stat(dest.name, dir_fd=parent, follow_symlinks=False)
        ):
            return
        rd = os.open('run', os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            fd = os.open(
                'run_manifest.json',
                os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY,
                dir_fd=rd,
            )
            try:
                a = os.fstat(fd)
                if not (
                    stat.S_ISREG(a.st_mode)
                    and a.st_nlink == 1
                    and a.st_size <= LIMIT
                    and a.st_uid in (uid, mps_uid)
                    and a.st_gid == pwd.getpwuid(uid).pw_gid
                    and a.st_mtime >= start
                ):
                    return
                manifest = os.read(fd, LIMIT)
            finally:
                os.close(fd)
        finally:
            os.close(rd)
    finally:
        os.close(parent)
    try:
        obj = json.loads(manifest)
        if not isinstance(obj, dict) or not re.search(
            r'(?:^|[-_])j?' + job + r'$', str(obj.get('run_id', ''))
        ):
            return
        config = obj.get('config')
        if not isinstance(config, dict):
            return
        phases = [
            k[:-8]
            for k in config
            if k.endswith('_updates') and ('"' + k + '"').encode() in data
        ]
        if len(phases) != 1:
            return
        rows = analyze_run(
            [
                (Path('run_manifest.json'), manifest),
                (Path(phases[0] + '.metrics.jsonl'), data),
            ]
        )
        if len(rows) == 1:
            return [rows[0]['unit'], rows[0]['current'], rows[0]['total']]
    except (ValueError, RecursionError):
        return


def read_as_owner(dest, st, start, uid, mps_uid, job, owner):
    if uid < 1000:
        return None
    group = pwd.getpwuid(uid).pw_gid
    if group < 1:
        return None
    reader, writer = os.pipe()
    pid = os.fork()
    if not pid:
        try:
            os.close(reader)
            os.setgroups([])
            os.setgid(group)
            os.setuid(uid)
            fd = os.open(
                dest, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_NOFOLLOW
            )
            if not os.path.samestat(st, os.fstat(fd)):
                return
            data = os.pread(fd, LIMIT, max(0, st.st_size - LIMIT))
            os.close(fd)
            point = extract(data)
            if (
                not point
                and b'"update"' in data
                and owned_directory(dest, owner, job)
                and dest.parent.name == job
            ):
                point = structured(dest, data, st, start, uid, mps_uid, job)
            if point:
                os.write(writer, json.dumps(point).encode())
        finally:
            os._exit(0)
    os.close(writer)
    try:
        raw = os.read(reader, 128)
    finally:
        os.close(reader)
        os.waitpid(pid, 0)
    if raw:
        return json.loads(raw)


def sample(jobs, member, mps_uid, now):
    streams = {}
    seen = set()
    for cg in Path('/proc').glob('[0-9]*/cgroup'):
        try:
            text = cg.read_text()
            m = re.search(r'job_(\d+)', text)
            if not m or m[1] not in jobs or not member(m[1], text):
                continue
            job = m[1]
            start, uid, owner = jobs[job]
            if cg.parent.stat().st_uid not in (uid, mps_uid):
                continue
            path = cg.parent / 'fd/1'
            st = path.stat()
            identity = (st.st_dev, st.st_ino)
            if (
                (job, identity) in seen
                or not stat.S_ISREG(st.st_mode)
                or (
                    st.st_uid != uid
                    and not (
                        st.st_uid == mps_uid
                        and st.st_gid == pwd.getpwuid(uid).pw_gid
                        and owned_directory(Path(os.readlink(path)), owner, job)
                    )
                )
                or st.st_nlink != 1
                or not start <= st.st_mtime <= now + 2
                or now - st.st_mtime > 120
            ):
                continue
            seen.add((job, identity))
            if len(seen) > 128:
                break
            dest = Path(os.readlink(path))
            if not dest.is_absolute() or not member(job, cg.read_text()):
                continue
            point = read_as_owner(dest, st, start, uid, mps_uid, job, owner)
            if point:
                streams.setdefault(job, []).append([start, int(st.st_mtime), *point])
        except OSError:
            continue
    return {k: rows[0] for k, rows in streams.items() if len(rows) == 1}


def main():
    sys.path[:0] = [BIN, '/usr/libexec', str(Path(__file__).resolve().parent)]
    import lab_failure

    now = int(time.time())
    rows = sample(
        trusted_jobs(lab_failure.NODE),
        lab_failure.batch_member,
        pwd.getpwnam('_labmps').pw_uid,
        now,
    )
    with tempfile.NamedTemporaryFile(mode='w', dir=ROOT, delete=False) as f:
        json.dump(rows, f)
        os.fchown(f.fileno(), 0, pwd.getpwnam('slurm').pw_gid)
        os.fchmod(f.fileno(), 0o640)
    os.replace(f.name, ROOT / 'sample.json')


if __name__ == '__main__':
    main()
