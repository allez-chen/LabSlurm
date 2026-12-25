"""Observe CLI lifecycle without retaining argv, free-form fields or command output."""

import json, os, pwd, re, secrets, signal, subprocess, sys, syslog

ROOT = '/opt/lab-slurm/'
REAL = {k: ROOT + '25.11.9/bin/' + k for k in ['scancel', 'scontrol']}
REAL['lab-cancel'] = ROOT + 'bin/lab-cancel'
OPS = {
    'suspend',
    'resume',
    'hold',
    'uhold',
    'release',
    'requeue',
    'requeuehold',
    'update',
    'notify',
    'top',
    'reboot',
    'checkpoint',
    'cancelreboot',
}
ID = r'[0-9][0-9_.,+%:\[\]-]{0,180}'


def parse(tool, args):
    op = 'cancel'
    sig = 'default' if tool != 'scontrol' else ''
    jobs = []
    if tool == 'scontrol':
        idx = next((i for i, s in enumerate(args) if s.lower() in OPS), None)
        if idx is None:
            return None
        op = args[idx].lower()
        tail = args[idx + 1 :]
        if op == 'update':
            jobs = [a.split('=', 1)[1] for a in tail if a.lower().startswith(('jobid=', 'job=', 'stepid='))]
            if not jobs:
                return None
        else:
            jobs = [a.split('=', 1)[-1] for a in tail if re.fullmatch(r'(?i)(?:jobid=)?' + ID, a)]
            if op == 'notify':
                jobs = jobs[:1]
    else:
        i = 0
        while i < len(args):
            a = args[i]
            i += 1
            if a in ('-s', '--signal'):
                sig = args[i] if i < len(args) else 'unknown'
                i += 1
            elif a.startswith('--signal='):
                sig = a.split('=', 1)[1]
            elif a.startswith('-s') and len(a) > 2:
                sig = a[2:]
            elif a in (
                '-A',
                '--account',
                '-M',
                '--clusters',
                '-n',
                '--name',
                '-p',
                '--partition',
                '-q',
                '--qos',
                '-R',
                '--reservation',
                '-t',
                '--state',
                '-u',
                '--user',
                '-w',
                '--nodelist',
                '--wckey',
                '--ctld-filter',
            ):
                i += 1
            elif re.fullmatch(ID, a):
                jobs.append(a)
        if sig != 'default':
            op = 'signal'
            sig = sig.upper()
            try:
                sig = (
                    signal.Signals(int(sig)).name
                    if sig.isdigit()
                    else signal.Signals[sig if sig.startswith('SIG') else 'SIG' + sig].name
                )
            except (ValueError, KeyError):
                sig = 'unknown'
    return op, sig, [a for a in jobs if re.fullmatch(ID, a)]


def run():
    tool = sys.argv[1]
    args = sys.argv[2:]
    exe = REAL[tool]
    spec = parse(tool, args)
    if not spec:
        os.execv(exe, [exe, *args])
    op, sig, jobs = spec
    try:
        actor = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        actor = '?'
    event = {
        'tool': tool,
        'op': op,
        'sig': sig,
        'jobs': jobs[:128],
        'count': len(jobs),
        'actor': actor,
        'request': secrets.token_hex(12),
        'ppid': os.getppid(),
    }

    def emit(status, rc=None):
        try:
            syslog.openlog('lab-job-action', syslog.LOG_PID, syslog.LOG_AUTHPRIV)
            syslog.syslog(
                syslog.LOG_NOTICE, json.dumps(dict(event, result=status, rc=rc), separators=(',', ':'))
            )
        except Exception:
            pass

    emit('requested')
    try:
        rc = subprocess.call([exe, *args])
    except OSError:
        emit('exec_error', 127)
        raise
    except KeyboardInterrupt:
        emit('interrupted', 130)
        return 130
    emit('ok' if rc == 0 else 'failed', rc)
    return rc if rc >= 0 else 128 - rc


if __name__ == '__main__':
    sys.exit(run())
