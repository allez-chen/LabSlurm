"""Poll a stable GitHub release on the hub and apply signed LAN snapshots locally."""
import base64
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path('/var/lib/lab-release')
CACHE = Path('/shared/tools/lab-release/current.json')
VERSION_FILE = Path('/etc/slurm/lab-release-version')
MAX = 8 * 1024 * 1024
MARK = re.compile(r'@@([A-Z_0-9]+)@@')


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode()


def version(tag):
    require(re.fullmatch(r'[vV]?[0-9]{1,6}\.[0-9]{1,6}(?:\.[0-9]{1,6})?', tag), 'expected vX.Y.Z')
    parts = [int(x) for x in tag.lstrip('vV').split('.')]
    return tuple(parts + [0] * (3 - len(parts)))


def atomic(path, data, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.release-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        os.replace(name, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def display_version(tag):
    return 'V' + '.'.join(map(str, version(tag)))


def publish_version(policy):
    """Publish only the committed tag, without exposing the private policy."""
    data = (display_version(policy['tag']) + '\n').encode('ascii')
    if VERSION_FILE.is_file() and VERSION_FILE.read_bytes() == data:
        return
    atomic(VERSION_FILE, data, 0o644)


def get(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'LabSlurm-Release'})
    with urllib.request.urlopen(request, timeout=20) as response:
        require(response.url == url, 'unexpected release redirect')
        data = response.read(MAX + 1)
    require(len(data) <= MAX, 'oversize response')
    return data


def select_release(info, owner_id, installed):
    if info.get('draft') or info.get('prerelease') or not info.get('published_at'):
        return None
    require(info['author']['id'] == owner_id, 'unapproved release author')
    tag = info['tag_name']
    return tag if version(tag) > version(installed) else None


def fetch(policy, installed):
    repo = policy['repo']
    url = 'https://api.github.com/repos/' + repo
    try:
        info = json.loads(get(url + '/releases/latest'))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            print('No stable release visible')
            return
        raise
    tag = select_release(info, policy['owner'], installed)
    if not tag:
        return
    commit = json.loads(get(url + '/commits/' + tag))['sha']
    require(re.fullmatch('[0-9a-f]{40}', commit), 'invalid revision')
    compare = json.loads(get(url + '/compare/' + commit + '...main?per_page=1'))
    require(compare['status'] in ('ahead', 'identical'), 'release not on main')
    floor = policy.get('local_revision') or policy.get('commit')
    if floor and floor != commit:
        require(re.fullmatch('[0-9a-f]{40}', floor), 'invalid installed revision')
        relation = json.loads(get(url + '/compare/' + floor + '...' + commit + '?per_page=1'))
        require(relation['status'] in ('ahead', 'identical'), 'release predates installed fixes')
    raw = get('https://codeload.github.com/' + repo + '/tar.gz/' + commit)
    return dict(repo=repo, tag=tag, commit=commit, archive=base64.b64encode(raw).decode())


def sign(packet, private):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    signature = Ed25519PrivateKey.from_private_bytes(private).sign(canonical(packet))
    return canonical(dict(packet=packet, signature=signature.hex()))


def verify(raw, public, repo):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    require(len(raw) <= MAX, 'oversize LAN packet')
    envelope = json.loads(raw)
    packet = envelope['packet']
    Ed25519PublicKey.from_public_bytes(public).verify(
        bytes.fromhex(envelope['signature']), canonical(packet))
    require(packet['repo'] == repo, 'wrong repository')
    version(packet['tag'])
    return packet


def files(packet):
    result = {}
    total = 0
    buf = base64.b64decode(packet['archive'], validate=True)
    prefix = packet['repo'].split('/')[-1] + '-' + packet['commit'] + '/'
    import gzip
    # Bound decompressed headers, extended metadata and padding as well as file bytes.
    limit = MAX + 4 * 1024 * 1024
    with gzip.GzipFile(fileobj=io.BytesIO(buf)) as compressed:
        raw = compressed.read(limit + 1)
    require(len(raw) <= limit, 'oversize release archive')
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
        for member in archive:
            if member.isdir():
                continue
            name = member.name[len(prefix):]
            total += member.size
            require(member.name.startswith(prefix) and member.type in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    and name and not name.startswith('/') and '..' not in name.split('/')
                    and name not in result and len(result) < 2048 and 0 <= member.size <= MAX
                    and total <= MAX, 'invalid release member')
            result[name] = archive.extractfile(member).read()
    return result


def pin(policy):
    """Pin installation directories during trusted bootstrap, never from release input."""
    for name, spec in policy['targets'].items():
        p = Path(name)
        parent = p.parent.stat()
        require(parent.st_uid == 0 and not parent.st_mode & 0o022, 'untrusted target directory')
        spec['parent'] = [parent.st_dev, parent.st_ino]
        require(digest(p.read_bytes()) == spec['sha256'], 'initial file mismatch ' + name)


def replace_target(path, before, data, mode, identity):
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        st = os.fstat(fd)
        require([st.st_dev, st.st_ino] == identity and st.st_uid == 0 and not st.st_mode & 0o022,
                'target directory changed')
        pinned = Path('/proc/self/fd') / str(fd) / path.name
        meta = pinned.lstat()
        require(stat.S_ISREG(meta.st_mode) and meta.st_uid == meta.st_gid == 0 and meta.st_nlink == 1,
                'target replaced')
        require(digest(pinned.read_bytes()) == before, 'concurrent change')
        atomic(pinned, data, mode)
    finally:
        os.close(fd)


def approved_bytes(installed, expected, incoming, path):
    """A reviewed release may already be in place. Unknown local bytes are never adopted."""
    require(digest(installed) == expected or installed == incoming, 'local changes ' + path)


def approved_template(installed, source, values, path):
    expected = MARK.sub(lambda m: values[m[1]], source.decode()).encode()
    require(installed == expected, 'local changes ' + path)


def plan(policy, sources, tag=None, *, verified=None):
    values = dict(policy['values'], RELEASE_VERSION=display_version(tag or policy['tag']))
    # The repository cannot choose paths, permissions, command lines or site values.
    for name, expected in policy['manual'].items():
        require(name in sources and digest(sources[name]) == expected, 'maintenance needed: ' + name)
    changes = {}
    for path, spec in policy['targets'].items():
        src = spec['source']
        text = sources[src].decode()
        if src.endswith('.in'):
            text = MARK.sub(lambda m: values[m[1]], text)
        data = text.encode()
        require(not MARK.search(text), 'unresolved placeholder')
        p = Path(path)
        st = p.lstat()
        require(stat.S_ISREG(st.st_mode) and st.st_uid == st.st_gid == 0 and st.st_nlink == 1
                and stat.S_IMODE(st.st_mode) == spec['mode'] and not os.listxattr(p), 'metadata drift ' + path)
        old = p.read_bytes()
        if old != data and digest(old) != spec['sha256'] and src.endswith('.in'):
            # A manual rollout keeps the previous tag until the formal release.
            # Render the SAME authenticated source, changing only the version variable.
            previous = dict(values, RELEASE_VERSION=display_version(policy['tag']))
            approved_template(old, sources[src], previous, path)
        else:
            approved_bytes(old, spec['sha256'], data, path)
        if verified is not None:
            verified[path] = digest(data)
        if old == data:
            continue
        if p.suffix == '.py' or (text.startswith('#!') and 'python' in text.splitlines()[0]):
            compile(text, path, 'exec')
        elif text.startswith('#!'):
            subprocess.run(['/bin/bash', '--noprofile', '--norc', '-n'], input=data, check=True, timeout=5)
        changes[path] = (old, data, spec['mode'])
    return changes


def run(*args):
    return subprocess.check_output(args, text=True, timeout=20).strip()


def handoff_lock(directory=Path('/run/lab-controller-handoff')):
    directory.mkdir(mode=0o700, exist_ok=True)
    st = directory.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
            'unsafe handoff directory')
    fd = os.open(directory/'operation.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW |
                 os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    meta = os.fstat(fd)
    if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != 0
            or meta.st_nlink != 1 or meta.st_mode & 0o022):
        os.close(fd)
        raise ValueError('unsafe handoff lock')
    return os.fdopen(fd, 'r+')


def healthy(web, local_only=False):
    if not web:
        return
    if not local_only:
        require(run('/opt/lab-slurm/25.11.9/bin/scontrol', 'ping').count('is UP') == 2, 'controller unavailable')
        sync = json.loads(Path('/run/lab-ha-last-sync.json').read_bytes())
        require(sync['ok'] and -5 <= time.time() - sync['ts'] < 85, 'stale HA sync')
    require(run('curl', '--noproxy', '*', '-fsS', '--max-time', '4', '-o', '/dev/null',
                '-w', '%{http_code}', 'http://127.0.0.1:%d/api/status' % web) == '200', 'dashboard unhealthy')


def reload_web(port, local_only=False):
    run('systemctl', 'restart', 'lab-slurm-web.service')
    for attempt in range(15):
        time.sleep(.5)
        try:
            healthy(port, local_only=local_only)
            return
        except (ValueError, subprocess.SubprocessError, OSError):
            if attempt == 14:
                raise


def rollback(tx):
    meta = json.loads((tx / 'changes').read_bytes())
    original = json.loads((tx / 'policy').read_bytes())
    for path, (before, after, mode) in reversed(list(meta['files'].items())):
        p = Path(path)
        saved = (tx / before).read_bytes()
        require(digest(saved) == before and digest(p.read_bytes()) in (before, after), 'rollback drift')
        if digest(p.read_bytes()) == after:
            replace_target(p, after, saved, mode, original['targets'][path]['parent'])
    atomic(ROOT / 'policy.json', (tx / 'policy').read_bytes())
    publish_version(original)
    (ROOT / 'pending').unlink()
    if meta['web']:
        reload_web(meta['web'], local_only=True)


# The web reload cannot refresh code imported once by other long-running services.
# A maintenance rollout can drain them without discarding pending evidence.
RESIDENTS = {
    'lab-failure-collector': ('lab_failure.py','lab_launch_trace.py'),
    'lab-cpu-auto': ('lab_cpu_agent.py','lab_cpu.py','lab_auto.py'),
    'lab-elastic': ('lab_elastic.py',),
    'lab-vram-guard': ('lab_vram_loan.py','lab_gpu_activity.py','lab_vram_probe.py'),
    'lab-vram': ('lab_vram_probe.py','lab_gpu_activity.py'),
    'lab-gpu-activity': ('lab_gpu_activity.py',),
    'lab-gpu-recorder': ('lab_gpu_recorder.py',),
    'lab-dram': ('lab_dram.py',),
    'lab-progress': ('lab-progress','lab_failure.py'),
    'lab-storage-acl': ('lab_storage_acl.py',),
}


def resident_changes(changes):
    changed = {Path(k).name for k in changes}
    return {unit:sorted(changed.intersection(paths)) for unit,paths in RESIDENTS.items()
            if changed.intersection(paths)}


def collector_receipt(pid, now, receipt, deployed):
    require(type(pid) is int and pid>1 and receipt.get('pid') == pid
            and receipt.get('endpoint') == '/run/lab-failure-collector.sock'
            and receipt.get('loaded_sha256') == digest(deployed)
            and type(receipt.get('ts')) in (float, int) and -3 <= now-receipt['ts'] <= 30
            and type(receipt.get('since')) is int and 0 < receipt['since'] <= receipt['ts']
            and type(receipt.get('classified')) is int and receipt['classified'] >= 0
            and type(receipt.get('pending')) is int and 0 <= receipt['pending'] <= 128,
            'unverified live failure collector')
    return {k:receipt.get(k) for k in ('pid','endpoint','since','pending','classified','loaded_sha256','ts')}


def runtime_status():
    pid = int(run('systemctl','show','lab-failure-collector.service','-p','MainPID','--value'))
    require(run('systemctl','is-active','lab-failure-collector.socket') == 'active',
            'failure collector socket is not active')
    r = json.loads(Path('/run/lab-failure-collector/status.json').read_bytes())
    return collector_receipt(pid,time.time(),r,Path('/opt/lab-slurm/bin/lab_failure.py').read_bytes())


def deploy(policy, packet, changes, *, reviewed=None, verified=None):
    affected = resident_changes(changes)
    require(not affected, 'maintenance needed: resident services ' + ', '.join(sorted(affected)))
    if '/opt/lab-slurm/bin/lab_failure.py' in policy.get('targets',{}):
        runtime_status()
    web = policy['web'] if any(p.endswith('.py') for p in changes) else 0
    healthy(policy['web'])
    tx = Path(tempfile.mkdtemp(prefix='rollback-', dir=ROOT))
    atomic(tx / 'policy', canonical(policy))
    table = {}
    for path, (before, after, mode) in changes.items():
        atomic(tx / digest(before), before)
        table[path] = [digest(before), digest(after), mode]
    atomic(tx / 'changes', canonical(dict(files=table, web=web)))
    atomic(ROOT / 'pending', tx.name.encode())
    try:
        for path, (before, after, mode) in changes.items():
            require(Path(path).read_bytes() == before, 'concurrent change')
            replace_target(Path(path), digest(before), after, mode, policy['targets'][path]['parent'])
            require(Path(path).read_bytes() == after, 'write verification failed')
            policy['targets'][path]['sha256'] = digest(after)
        if web:
            reload_web(web)
        healthy(policy['web'])
        if reviewed is not None:
            policy = reviewed
        else:
            for path, spec in policy['targets'].items():
                spec['sha256'] = (verified or {}).get(path, spec['sha256'])
            policy.pop('local_revision', None)
        policy.update(tag=packet['tag'], commit=packet['commit'])
        if policy.get('targets'):
            check_installed(policy)
        policy.pop('local_header', None)
        atomic(ROOT / 'policy.json', canonical(policy))
        publish_version(policy)
        (ROOT / 'pending').unlink()
    except Exception:
        rollback(tx)
        raise
    print('Applied', packet['tag'], packet['commit'], len(changes), 'backup', tx.name)


def check_installed(policy, metadata_only=False):
    # Run even without a new release. Keep the old service running on any mismatch.
    targets = policy['targets']
    identity = '/opt/lab-slurm/bin/lab_billing_identity.py'
    require(targets.get(identity, {}).get('source') == 'src/policy/lab_billing_identity.py',
            'noncanonical billing identity source')
    for name, spec in targets.items():
        p = Path(name)
        meta = p.lstat()
        parent = p.parent.stat()
        require([parent.st_dev, parent.st_ino] == spec['parent'] and parent.st_uid == 0
                and not parent.st_mode & 0o022, 'target directory changed ' + name)
        require(stat.S_ISREG(meta.st_mode) and meta.st_uid == meta.st_gid == 0
                and meta.st_nlink == 1 and stat.S_IMODE(meta.st_mode) == spec['mode']
                and meta.st_size <= MAX and (metadata_only or digest(p.read_bytes()) == spec['sha256']),
                'installed target drift: ' + name)


def main():
    os.umask(0o077)
    lock = (ROOT / 'lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    policy = json.loads((ROOT / 'policy.json').read_bytes())
    if policy['web']:
        handoff = handoff_lock()
        fcntl.flock(handoff, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if (ROOT / 'pending').exists():
        rollback(ROOT / (ROOT / 'pending').read_text())
        return
    if (ROOT / 'paused').exists() or list(Path('/etc/slurm').glob('lab-controller-*.json')):
        return
    check_installed(policy, metadata_only=True)
    publish_version(policy)
    public = bytes.fromhex(policy['public'])
    outgoing = ROOT / 'outgoing'
    if policy['hub'] and outgoing.exists():
        staged = outgoing.read_bytes()
        saved = verify(staged, public, policy['repo'])
        if saved['tag'] == policy['tag'] and saved['commit'] == policy.get('commit'):
            atomic(CACHE, staged, 0o644)
        outgoing.unlink()
    if policy['hub']:
        require(os.path.ismount('/shared') or any(
            entry.split()[4] == '/shared' for entry in Path('/proc/self/mountinfo').read_text().splitlines()
        ), 'shared storage unavailable')
        packet = fetch(policy, policy['tag'])
        if not packet:
            check_installed(policy)
            return
        raw = sign(packet, (ROOT / 'signing.key').read_bytes())
    else:
        if not CACHE.exists():
            check_installed(policy)
            return
        with CACHE.open('rb') as f:
            raw = f.read(MAX + 1)
    packet = verify(raw, public, policy['repo'])
    if version(packet['tag']) <= version(policy['tag']):
        check_installed(policy)
        return
    verified = {}
    changes = plan(policy, files(packet), packet['tag'], verified=verified)
    if policy['hub']:
        atomic(outgoing, raw)
    deploy(policy, packet, changes, verified=verified)
    if policy['hub']:
        atomic(CACHE, raw, 0o644)
        outgoing.unlink()


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--runtime-status']:
        print(json.dumps(runtime_status(),sort_keys=True))
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit('Expected no arguments or --runtime-status')
