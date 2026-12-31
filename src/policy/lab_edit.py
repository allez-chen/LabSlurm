"""Restricted resource amendments. Never change the sealed command or Slurm spool."""

import argparse
import base64
import hashlib
import hmac
import json
import re
import subprocess

import lab_plan as plan

BIN = '/opt/lab-slurm/25.11.9/bin/'
POOL = '/opt/lab-slurm/bin/lab-pool-exec'
MPS = '/opt/lab-slurm/bin/lab-shared-mps'
PREFIX = 'edit1-'
JID = re.compile(r'[1-9][0-9]{0,8}')


class Refused(ValueError):
    pass


def parse(args):
    parser = argparse.ArgumentParser(
        prog='lab-update',
        allow_abbrev=False,
        description='Edit your pending lab-submit job in place. Omitted options are preserved.',
    )
    parser.add_argument('job')
    parser.add_argument('--vram', type=int, help='GPU budget in GiB')
    parser.add_argument('--gpus', type=int, help='Physical GPU count for whole or multi-GPU jobs (1..16)')
    parser.add_argument('--cpus', help='CPU count or auto')
    parser.add_argument('--mem', help='Host RAM: 12G, 4096M or auto. Bare numbers are MiB, minimum 64 MiB')
    parser.add_argument('--time', help='Time limit, minutes or [days-]hh:mm:ss')
    place = parser.add_mutually_exclusive_group()
    place.add_argument('--auto', action='store_true', help='Return to automatic node selection')
    place.add_argument('--strict', '-w', choices=sorted(plan.PART))
    place.add_argument('--prefer', choices=sorted(plan.PART))
    parser.add_argument('--prefer-wait', help='New preference interval, e.g. 5m')
    parser.add_argument('--dry-run', action='store_true')
    opts = parser.parse_args(args)
    if not JID.fullmatch(opts.job):
        parser.error('Specify one numeric job ID')
    if opts.prefer_wait and not opts.prefer:
        parser.error('--prefer-wait requires --prefer')
    if not any(
        v is not None and v is not False for k, v in vars(opts).items() if k not in ('job', 'dry_run')
    ):
        parser.error('Provide at least one change')
    return opts


def cli(args):
    parse(args)
    return subprocess.run(
        ['/usr/libexec/lab-submit-broker', '--update'], input=json.dumps(args), text=True
    ).returncode


def admin(j):
    if not JID.fullmatch(j):
        raise Refused('Invalid job')
    text = subprocess.check_output(
        [BIN + 'squeue', '-h', '-j', j, '-O', 'JobID:12,admin_comment:4096'], timeout=5, text=True
    )
    lines = text.splitlines()
    if len(lines) != 1 or lines[0][:12].strip() != j:
        raise Refused('Job disappeared or ambiguous')
    return lines[0][12:].strip()


def box(secret):
    from cryptography.fernet import Fernet

    return Fernet(base64.urlsafe_b64encode(hmac.new(secret, b'lab/edit/v1', hashlib.sha256).digest()))


def encode(secret, record):
    raw = json.dumps(record, sort_keys=True, separators=(',', ':')).encode()
    token = PREFIX + box(secret).encrypt(raw).decode()
    if len(token) > 3900:
        raise Refused('Placement metadata too large')
    return token


def decode(secret, token, j):
    from cryptography.fernet import InvalidToken

    if not token.startswith(PREFIX) or len(token) > 3900:
        raise Refused('Invalid placement metadata')
    try:
        r = json.loads(box(secret).decrypt(token[len(PREFIX) :].encode()))
    except InvalidToken as exc:
        raise Refused('Invalid placement signature') from exc
    if r['job'] != j:
        raise Refused('Wrong job')
    return r


def unwrap(cmd):
    """Recognize only the exact output and MPS wrapper boundaries."""
    cut = cmd.index('--') + 1 if cmd[0] == POOL else 0
    prefix, rest = cmd[:cut], cmd[cut:]
    if rest and rest[0] == 'env':
        i = 1
        while i < len(rest) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', rest[i]):
            i += 1
        if rest[i : i + 1] == [MPS]:
            return prefix, rest[1:i], rest[i + 1 :]
    return prefix, [], rest


def apply_edit(payload, token, j, node, secret, signature):
    if not token.startswith(PREFIX):
        return
    if payload.get('cpu_only'):
        raise Refused('Cannot attach GPU placement to a CPU-only job')
    record = decode(secret, token, j)
    if not hmac.compare_digest(signature, record['signature']) or node not in record['targets']:
        raise Refused('Execution payload or node mismatch')
    payload['targets'] = record['targets']
    payload['cpu_auto'] = record['cpu_auto']
    payload['gpu_count'] = record['plan'].get('gpus', 1)
    payload['multi_widths'] = (record['plan']['widths'] if payload['gpu_count'] > 1
                               and not record['plan']['whole'] else {})
    prefix, env, command = unwrap(payload['cmd'])
    if env:
        width = record['plan']['widths'][node]
        if width * 4 == plan.HARDWARE[node][0]:
            payload['cmd'] = prefix + command
        else:
            keep = [
                x
                for x in env
                if x.split('=', 1)[0]
                not in ('LAB_MPS_PLAN', 'LAB_MPS_SHARD_COUNT', 'LAB_MPS_MEM_LIMIT')
            ]
            payload['cmd'] = (
                prefix
                + ['env', f'LAB_MPS_MEM_LIMIT={width*4}G', f'LAB_MPS_SHARD_COUNT={width}']
                + keep
                + [MPS]
                + command
            )


def lock(j):
    import contextlib
    import fcntl
    from pathlib import Path

    @contextlib.contextmanager
    def locked():
        if not JID.fullmatch(j):
            raise Refused('Invalid job ID')
        # Root-only lock stripes bound disk use and cover automatic pending edits.
        p = Path('/run/lab-auto') / ('edit-%02d.lock' % (int(j) % 64))
        with p.open('a') as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    return locked()


def pending_markers():
    rows = subprocess.check_output(
        [BIN + 'squeue', '-ha', '-t', 'PD', '-O', 'JobID:12,admin_comment:4096'], text=True, timeout=3
    )
    return {
        line[:12].strip(): line[12:].strip()
        for line in rows.splitlines()
        if line[12:].strip().startswith(PREFIX)
    }


def age_credit(anchor, current, now):
    # Changing Partition restarts native AccrueTime. Only restore lost
    # age points. Never count time spent behind another job of this owner.
    if not 0 < anchor < current <= now:
        return 0

    def points(start):
        return min(2000, (now - start) * 2000 // 604800)

    return points(anchor) - points(current)


def reconcile_age(markers, jobs, secret, now, epoch):
    tracked = {}
    for job in jobs:
        j = job['id']
        if not job['priority'] or j not in markers:
            continue
        try:
            rec = decode(secret, markers[j], j)
            anchor = rec['plan'].get('age_anchor')
            if (
                anchor
                and job['start'] <= anchor
                and epoch(rec['submitted']) == job['start']
                and rec['tag'] == job['tag']
            ):
                tracked[j] = (anchor, job)
        except (ValueError, KeyError, TypeError):
            continue
    if not tracked:
        return

    def read(*args):
        return subprocess.check_output(
            [BIN + args[0], *args[1:]], timeout=3, text=True, stderr=subprocess.DEVNULL
        ).splitlines()

    actual = {}
    for line in read('sprio', '-h', '-o', '%i %S'):
        cols = line.split()
        if len(cols) == 2 and cols[0] in tracked and cols[1].isdigit():
            actual[cols[0]] = int(cols[1])
    for line in read('squeue', '-ha', '-t', 'PD', '-O', 'JobID:12,SubmitTime:22,AccrueTime:22'):
        parts = line.split()
        if len(parts) != 3 or parts[0] not in actual:
            continue
        j, sub, age = parts
        anchor, job = tracked[j]
        if epoch(sub) != job['start'] or not epoch(age):
            continue
        wanted = age_credit(anchor, epoch(age), now)
        if wanted == actual[j]:
            continue
        try:
            with lock(j):
                if admin(j) != markers[j]:
                    continue
                gres = (
                    'shard:' + str(job['width'] * job.get('gpus',1))
                    if job['width']
                    else 'gpu:' + str(job.get('gpus', 1))
                )
                if read('squeue', '-h', '-j', j, '-t', 'PD', '-o', '%b') != ['gres/' + gres]:
                    continue
                read('scontrol', 'update', 'JobId=' + j, 'Gres=' + gres, 'SiteFactor=' + str(wanted))
        except (OSError, subprocess.SubprocessError, Refused):
            continue
