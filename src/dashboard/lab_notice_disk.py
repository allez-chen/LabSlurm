"""Bounded personal Home summaries for dashboard reminders.

Scheduling never performs I/O. The account controller runs the fixed local
measurement as the validated account. No paths or credentials cross the API.
"""

import importlib.util
import json
import os
from pathlib import Path
import pwd
import queue
import re
import stat
import subprocess
import threading
import time

_ROUTE_FILE = '/usr/libexec/lab_route.py'
_WINDOW = Path('/etc/slurm/uid-window.json')
_DU_TIMEOUT = 22
_KEYS = ('primary_user', 'login_node', 'login_user', 'uid', 'gid')
_queue = queue.Queue(maxsize=24)
_lock = threading.Lock()
_worker = None
_pending = set()
_deadlines = {}
_samples = {}


def _require(ok):
    if not ok:
        raise ValueError('unverified home')


def _route():
    spec = importlib.util.spec_from_file_location('notice_route', _ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_mounts(home):
    # No stat on home or its children before ruling out nested, automounted
    # and bind-mounted trees. Even a bind mount can have the same st_dev.
    root_ok = False
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        target = left.split()[4].replace(r'\040', ' ')
        if target == '/':
            root_ok = right.split()[0] in ('ext4', 'xfs', 'btrfs')
        elif target in ('/home', home) or target.startswith(home + '/'):
            return False
    return root_ok


# Do not require libcap-ng support for "-all" on older hosts. Verify the
# post-setpriv process before anyone can enter the traversal. No site or user
# modules are imported. The Python process execs du under the same timeout.
_VERIFY = """
import sys,os
uid,gid=map(int,sys.argv[1:3])
with open('/proc/self/status') as f:
    status=dict(line.strip().split(':',1) for line in f if ':' in line)
if not (uid>=1000 and gid>=1000 and os.getresuid()==(uid,)*3 and os.getresgid()==(gid,)*3
        and not os.getgroups() and int(status['NoNewPrivs'])==1
        and all(int(status[k],16)==0 for k in ('CapInh','CapPrm','CapEff','CapAmb'))):
    sys.exit(126)
os.execv(sys.argv[3],sys.argv[3:])
"""


def _count(result):
    # du still emits the aggregate for readable entries if a subdirectory
    # is private. Only use such an aggregate as a lower bound, never as a
    # statement of total usage, free space or capacity for placement.
    _require(result.returncode in (0, 1) and re.fullmatch(rb'[0-9]{1,20}\s+\.\n?', result.stdout))
    return int(result.stdout.split()[0])


def _measure(account):
    home = '/home/' + account.pw_name
    _require(account.pw_dir == home and _check_mounts(home))
    flags = os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_RDONLY
    parent = os.open('/home', flags)
    try:
        top = os.fstat(parent)
        _require(top.st_uid == 0 and not top.st_mode & 0o022 and top.st_dev == os.stat('/').st_dev)
        fd = os.open(account.pw_name, flags, dir_fd=parent)
        try:
            before = os.fstat(fd)
            _require(
                stat.S_ISDIR(before.st_mode)
                and before.st_uid == account.pw_uid
                and before.st_dev == top.st_dev
            )
            # Pin the chosen directory, then permanently drop all supplementary
            # groups and privileges before traversing it. No shell or globbing.
            args = [
                '/usr/bin/setpriv',
                '--reuid=' + str(account.pw_uid),
                '--regid=' + str(account.pw_gid),
                '--clear-groups',
                '--no-new-privs',
                '/usr/bin/python3',
                '-I',
                '-S',
                '-B',
                '-c',
                _VERIFY,
                str(account.pw_uid),
                str(account.pw_gid),
                '/usr/bin/nice',
                '-n',
                '19',
                '/usr/bin/ionice',
                '-c',
                '3',
                '/usr/bin/du',
                '-sx',
                '-P',
                '--block-size=1',
                '--',
                '.',
            ]
            result = subprocess.run(
                args,
                cwd='/proc/self/fd/' + str(fd),
                pass_fds=(fd,),
                env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=_DU_TIMEOUT,
            )
            size = _count(result)
            _require(_check_mounts(home))
            after = os.stat(account.pw_name, dir_fd=parent, follow_symlinks=False)
            _require(os.path.samestat(before, after) and after.st_uid == account.pw_uid)
            return size
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def home_summary(req):
    """Node-side RPC, restricted to an existing identity on this host."""
    try:
        _require(os.geteuid() == 0 and not _WINDOW.exists())
        _require(
            set(req) == {'action', 'node', 'user', 'uid', 'primary_user'}
            and req['action'] == 'notice_home_summary'
        )
        route = _route()
        n, user, uid = req['node'], req['user'], req['uid']
        _require(route.local() == n and route.name(user) and type(uid) is int and 1000 <= uid < 60000)
        account = pwd.getpwnam(user)
        _require((account.pw_name, account.pw_uid) == (user, uid) and 1000 <= account.pw_gid < 60000)
        _require(pwd.getpwuid(uid).pw_name == user)
        owner, targets = route.resolve(n, user, uid)
        _require(req['primary_user'] == owner and targets.get(n) == dict(user=user, uid=uid))
        _require(not Path('/etc/slurm', 'lab-migrating-' + owner).exists())
        size = _measure(account)
        _require(not _WINDOW.exists() and pwd.getpwnam(user).pw_uid == uid)
        return dict(ok=True, node=n, user=user, uid=uid, scan_local=True, system_home=dict(bytes=size))
    except Exception:
        return dict(ok=False, error='Home summary unavailable')


def _members(s, api):
    owner, node, user, uid, gid = (s[k] for k in _KEYS)
    accounts = api['accounts']
    config = accounts.config()
    bound = config['users'].get(owner, {})
    matches = [
        k
        for k, rows in config['users'].items()
        if node in rows and (rows[node].get('user') == user or rows[node].get('uid') == uid)
    ]
    if bound or matches:
        _require(matches == [owner] and bound.get(node) == dict(user=user, uid=uid, gid=gid))
    else:
        _require(owner == user)
    members = {n: dict(user=v['user'], uid=v['uid']) for n, v in bound.items()}
    members.setdefault(node, dict(user=user, uid=uid))
    _require(all(n in accounts.NODES for n in members))
    return members


def _verified_node(n, row, api, settings):
    try:
        probe = json.loads((Path(api['STATE_DIR']) / (n + '.json')).read_text())
        return (
            probe['node'] == n
            and settings._fresh(probe['timestamp'], 120)
            and settings._verified(probe['user_uids'], row)
        )
    except settings.BAD_DATA:
        return False


def _refresh(s, api):
    import lab_notice_settings as settings

    _require(not _WINDOW.exists() and api['lab_email'].active())
    owner = s['primary_user']
    members = _members(s, api)
    login = s['login_node']
    _require(_verified_node(login, members[login], api, settings))
    with_errors = settings.BAD_DATA + (subprocess.SubprocessError, RuntimeError)
    try:
        cached = settings._read_disk(api, owner, members)
    except settings.BAD_DATA:
        cached = {}
    for key, (ts, _) in list(_samples.items()):
        if not settings._fresh(ts, settings.DISK_TTL):
            _samples.pop(key, None)
    for n, row in members.items():
        key = (owner, n, row['user'], row['uid'])
        if n in cached or key in _samples or not _verified_node(n, row, api, settings):
            continue
        _require(not _WINDOW.exists())
        try:
            req = dict(action='notice_home_summary', node=n, primary_user=owner, **row)
            result = api['call_node_userctl'](n, req, _DU_TIMEOUT + 10)
            _require(
                result.get('ok') is True
                and result.get('user') == row['user']
                and result.get('uid') == row['uid']
                and result.get('node') == n
                and result.get('scan_local') is True
            )
            size = result['system_home']['bytes']
            _require(type(size) is int and size >= 0)
        except with_errors:
            continue
        if len(_samples) >= 512:
            _samples.pop(next(iter(_samples)))
        _samples[key] = (time.time(), size)
    _require(not _WINDOW.exists() and api['lab_email'].active() and _members(s, api) == members)
    _require(_verified_node(login, members[login], api, settings))
    # A manual scan may have finished while RPCs were pending. Retain those
    # counts and add independently verified successful peers only.
    try:
        latest = settings._read_disk(api, owner, members)
    except settings.BAD_DATA:
        latest = {}
    records = dict(latest)
    for n, row in members.items():
        pair = _samples.get((owner, n, row['user'], row['uid']))
        if pair and n not in records and _verified_node(n, row, api, settings):
            records[n] = pair
    if records != latest:
        snapshot = dict(
            sampled={n: ts for n, (ts, _) in records.items()},
            homes={n: size for n, (_, size) in records.items()},
        )
        _require(settings._save_disk(owner, members, snapshot))
    # Missing peers follow the existing exponential backoff. A partial
    # summary survives web restarts and cannot extend healthy nodes' TTLs.
    _require(len(records) == len(members))
    return min(ts for ts, _ in records.values()) + settings.DISK_TTL


def _run():
    while True:
        key, s, api = _queue.get()
        try:
            try:
                expiry = _refresh(s, api)
                seconds, failures = max(60, min(86400, expiry - time.time())), 0
            except Exception:
                failures = min(5, _deadlines.get(key, (0, 0))[1] + 1)
                seconds = min(3600, 300 * 2 ** (failures - 1))
            with _lock:
                _deadlines[key] = (time.monotonic() + seconds, failures)
                if len(_deadlines) > 256:
                    _deadlines.pop(min(_deadlines, key=lambda k: _deadlines[k][0]))
                _pending.discard(key)
        finally:
            _queue.task_done()


def schedule(sess, api):
    """Queue metadata-only measurement, never perform I/O in the caller."""
    global _worker
    if not sess or not sess.get('is_personal'):
        return False
    s = {k: sess.get(k) for k in _KEYS}
    if any(
        not isinstance(s[k], str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}', s[k])
        for k in ('primary_user', 'login_node', 'login_user')
    ) or any(type(s[k]) is not int or not 1000 <= s[k] < 60000 for k in ('uid', 'gid')):
        return False
    key = tuple(s[k] for k in _KEYS)
    with _lock:
        if key in _pending or time.monotonic() < _deadlines.get(key, (0, 0))[0] or _queue.full():
            return False
        try:
            if _worker is None or not _worker.is_alive():
                _worker = threading.Thread(target=_run, daemon=True, name='lab-home-summary')
                _worker.start()
            _queue.put_nowait((key, s, api))
            _pending.add(key)
            return True
        except (queue.Full, RuntimeError):
            return False
