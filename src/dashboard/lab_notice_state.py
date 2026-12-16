"""Account-scoped dismissals. Only digests and expiry values are replicated."""

import fcntl, hashlib, json, os, re, tempfile, time, threading
from pathlib import Path

ROOT = Path('/var/lib/lab-slurm-notices')
_lock = threading.Lock()
_MAX_PER_OWNER = 4096


def digest(parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':')).encode()).hexdigest()


def owner(sess, api):
    if not sess or not sess.get('is_personal'):
        return
    key, node, user, uid, gid = [
        sess.get(k) for k in ('primary_user', 'login_node', 'login_user', 'uid', 'gid')
    ]
    if not user or not key or node not in api['NODES'] or type(uid) != int or not 1000 <= uid < 60000:
        return
    members = api['load_bindings']()['users']
    if key in members:
        if members[key].get(node) != dict(user=user, uid=uid, gid=gid):
            return
        return digest(['cluster', key])
    if user == key and not any(row.get(node, {}).get('user') == user for row in members.values()):
        return digest(['local', node, user, uid])


def clean(data):
    if not isinstance(data, dict):
        return {}
    now = int(time.time())
    out = {}
    for user, entries in data.items():
        if not re.fullmatch('[a-f0-9]{64}', user) or not isinstance(entries, dict):
            continue
        valid = {
            k: t
            for k, t in entries.items()
            if re.fullmatch('[a-f0-9]{40}', k)
            and type(t) is int
            and (t == 0 or now < t <= now + 8 * 86400)
        }
        if valid:
            out[user] = dict(
                sorted(valid.items(), key=lambda pair: pair[1] or 10**12, reverse=True)[:_MAX_PER_OWNER]
            )
    return out


def snapshot():
    try:
        return clean(json.loads((ROOT / 'hidden.json').read_text()))
    except (OSError, ValueError):
        return {}


def safe_snapshot():
    try:
        return snapshot()
    except Exception:
        return {}


def merge(changes):
    changes = clean(changes)
    if not changes:
        return
    with _lock:
        ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        if ROOT.is_symlink() or ROOT.stat().st_uid != os.geteuid() or ROOT.stat().st_mode & 0o077:
            raise PermissionError('unsafe state directory')
        with (ROOT / 'lock').open('a') as fp:
            fcntl.flock(fp, fcntl.LOCK_EX)
            old = snapshot()
            new = {key: dict(entries) for key, entries in old.items()}
            for user, entries in changes.items():
                group = new.setdefault(user, {})
                for key, expiry in entries.items():
                    current = group.get(key, expiry)
                    group[key] = 0 if not expiry or not current else max(current, expiry)
            new = clean(new)
            if old == new:
                return
            with tempfile.NamedTemporaryFile('w', dir=ROOT, delete=False) as f:
                json.dump(new, f, separators=(',', ':'))
                f.flush()
                os.fsync(f.fileno())
            os.replace(f.name, ROOT / 'hidden.json')
            fd = os.open(ROOT, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def sync(data):
    try:
        merge(data)
    except Exception as exc:
        print('notice replication skipped', type(exc).__name__, flush=True)
