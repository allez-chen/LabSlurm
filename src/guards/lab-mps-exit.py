"""Bounded Slurm pre-termination barrier. No application arguments or files."""
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import syslog
import tempfile
import time

STATE = Path('/run/lab-mps-exit')
UUID = re.compile(r'GPU-[a-fA-F0-9-]{36}')
GROUP = re.compile(r'(?:^|/)job_([1-9][0-9]{0,8})/step_(batch|[0-9]+)(?:/|$)')
CAUSES = {'timeout', 'preempt', 'cancel', 'requeue', 'abort', 'step', 'signal', 'host_oom', 'terminate'}


def identity(pid, uid, server=False):
    try:
        p = Path('/proc') / str(pid)
        # Read start ticks twice to reject PID reuse during inspection.
        def ticks():
            return int((p/'stat').read_text().rsplit(')', 1)[1].split()[19])
        before = ticks()
        if p.stat().st_uid != uid:
            return None
        if server:
            if not os.path.samefile(p/'exe', '/usr/bin/nvidia-cuda-mps-server'):
                return None
            return before if before == ticks() else None
        groups = set(GROUP.findall((p/'cgroup').read_text()))
        if len(groups) == 1 and before == ticks():
            return (*groups.pop(), before)
    except (OSError, ValueError, IndexError):
        pass
    return None


def devices():
    for p in Path('/proc/driver/nvidia/gpus').glob('*/information'):
        for line in p.read_text().splitlines():
            if line.startswith('GPU UUID:'):
                uuid = line.split(':', 1)[1].strip()
                if UUID.fullmatch(uuid):
                    yield uuid


def cmd(uuid, message, deadline):
    if not UUID.fullmatch(uuid):
        raise ValueError('invalid GPU UUID')
    path = '/tmp/mps-shared-' + uuid[4:16]
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError()
    result = subprocess.run(
        ['/usr/bin/setpriv', '--reuid=_labmps', '--regid=_labmps', '--clear-groups',
         '/usr/bin/nvidia-cuda-mps-control'],
        input=message+'\n', text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={'PATH':'/usr/bin:/bin','CUDA_MPS_PIPE_DIRECTORY':path},
        timeout=min(left, 1.2 if message.startswith('terminate_client') else .5), check=True)
    return result.stdout.split()


def ids(values):
    if any(not re.fullmatch('[1-9][0-9]{0,8}', x) for x in values):
        raise ValueError('unexpected MPS response')
    return sorted(set(map(int, values)))


def matching(item, job, scope):
    return item is not None and item[0] == job and (scope == 'all' or scope == item[1] or
                                                (scope == 'steps' and item[1].isdigit()))


def record(uuid, server, pid, item, cause, outcome, peers):
    ts = time.time_ns()
    row = dict(at=ts, uuid=uuid, server=server, pid=pid, job=item[0], step=item[1],
               cause=cause, outcome=outcome, peers=peers)
    path = STATE / f'{ts}-{pid}.json'
    with path.open('x') as f:
        json.dump(row, f, separators=(',', ':'))
    syslog.syslog(syslog.LOG_INFO if outcome in ('begin','ack') else syslog.LOG_WARNING,
                  f'job={item[0]} step={item[1]} client={pid} server={server} cause={cause} result={outcome}')


def attempt(job):
    path = STATE / ('instance-' + job)
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o077 or st.st_size > 160:
        raise ValueError('invalid process generation')
    saved = path.read_text().strip().split()
    if len(saved) != 2 or not saved[0].isdigit() or not re.fullmatch('[a-zA-Z0-9_-]{1,48}', saved[1]):
        raise ValueError('invalid launch generation')
    return int(saved[0]), saved[1], st.st_ino


def remember(job, start, sluid):
    if (not re.fullmatch('[1-9][0-9]{0,8}',job) or not start.isdigit()
            or not re.fullmatch('[a-zA-Z0-9_-]{1,48}',sluid)):
        raise ValueError('bad prolog evidence')
    with tempfile.NamedTemporaryFile(mode='w', dir=STATE, delete=False) as f:
        f.write(f'{int(start)} {sluid}\n')
    os.replace(f.name, STATE / ('instance-' + job))


def clean(job, scope, cause, uid, cards, *, lookup=identity, control=cmd, emit=record,
          preview=False, started=0, sluid="unknown", generation=attempt, report=None):
    deadline = time.monotonic()+3.4
    failed = False
    count = 0
    expected = generation(job)
    # Older running jobs predate the prolog marker. A known disagreement
    # on either identifier always prevents teardown of another attempt.
    if expected and ((started and expected[0] and started != expected[0]) or
                     (sluid != "unknown" and expected[1] != "unknown" and sluid != expected[1])):
        if report:
            report('all','different_attempt',0)
        return 0, True
    for uuid in cards:
        before = count
        outcome = 'no_match'
        try:
            servers = ids(control(uuid,'get_server_list',deadline))
            for server in servers:
                sid = lookup(server, uid, True)
                if sid is None:
                    continue
                query = f'get_client_list {server}'
                clients = {p:lookup(p,uid) for p in ids(control(uuid,query,deadline))}
                for pid, item in clients.items():
                    if not matching(item, job, scope):
                        continue
                    if (lookup(server,uid,True) != sid or pid not in ids(control(uuid,query,deadline))
                            or lookup(pid,uid) != item):
                        continue
                    if generation(job) != expected:
                        if report:
                            report(uuid, 'changed_attempt', count-before)
                        return count, True
                    count += 1
                    if preview:
                        continue
                    peers = [[p,v[0]] for p,v in clients.items() if v and v[0]!=job and lookup(p,uid)==v]
                    emit(uuid, server, pid, item, cause, 'begin', peers)
                    outcome = 'unconfirmed'
                    for _ in range(2):
                        if generation(job) != expected:
                            outcome = 'changed_attempt'
                            failed = True
                            break
                        if lookup(pid,uid) != item or lookup(server,uid,True) != sid:
                            outcome = 'gone'
                            break
                        try:
                            if control(uuid,f'terminate_client {server} {pid}',deadline) == ['0']:
                                outcome = 'ack'
                                break
                        except (OSError, ValueError, subprocess.SubprocessError):
                            pass
                    failed |= outcome == 'unconfirmed'
                    emit(uuid, server, pid, item, cause, outcome, peers)
        except (OSError, ValueError, subprocess.SubprocessError):
            outcome = 'control_error'
            failed = True
        if report:
            report(uuid, outcome, count-before)
    return count, failed


def main(args):
    if len(args) not in (4, 5):
        return 2
    job, scope, start, cause = args[:4]
    sluid = args[4] if len(args) == 5 else "unknown"
    if not re.fullmatch(r'unknown|s[a-zA-Z0-9]{13}', sluid):
        return 2
    if job == '--record' and os.geteuid() == 0:
        os.umask(0o077)
        STATE.mkdir(exist_ok=True,mode=0o700)
        st = STATE.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_mode & 0o077:
            return 2
        remember(scope, start, cause)
        return 0
    if (os.geteuid()!=0 or not re.fullmatch('[1-9][0-9]{0,8}',job)
            or not re.fullmatch('all|steps|batch|[0-9]{1,10}',scope)
            or not start.isdigit() or cause not in CAUSES | {'preview'}):
        return 2
    os.umask(0o077)
    syslog.openlog('lab-mps-exit',syslog.LOG_PID,syslog.LOG_DAEMON)
    STATE.mkdir(exist_ok=True,mode=0o700)
    st = STATE.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_mode & 0o077:
        return 2
    for old in STATE.glob('*.json'):
        try:
            if time.time()-old.stat().st_mtime > 300:
                old.unlink()
        except OSError:
            pass
    uid = pwd.getpwnam('_labmps').pw_uid
    # Bound the lock namespace. Concurrent duplicate termination RPCs serialize.
    with (STATE/('lock-'+str(int(job)%64))).open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        def report(card, status, matches):
            # Never infer a user cancellation from a generic teardown RPC.
            severity = syslog.LOG_WARNING if status in (
                'changed_attempt','different_attempt','control_error','unconfirmed') else syslog.LOG_INFO
            syslog.syslog(severity, f'job={job} start={start} sluid={sluid} step={scope} card={card} '
                          f'cause={cause} matches={matches} result={status}')
        count, failed = clean(job, scope, cause, uid, devices(), preview=cause=='preview',
                              started=int(start), sluid=sluid, report=report if cause != 'preview' else None)
    if cause=='preview':
        print('verified clients', count, 'control errors', failed)
    return int(failed)


if __name__=='__main__':
    sys.exit(main(sys.argv[1:]))
