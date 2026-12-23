"""Off-host Slurm accounting snapshots over the restricted controller SSH channel."""
import gzip
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from cryptography.fernet import Fernet

ROOT = Path('/var/lib/lab-acct-archive')
KEY = Path('/etc/slurm/lab-acct-backup.key')
DB = 'slurm_acct_db'
LIMIT = 64 * 1024**2
MAGIC = b'lab-slurm-accounting-v1\0'


def box():
    s = KEY.lstat()
    if not KEY.is_file() or KEY.is_symlink() or s.st_uid or s.st_mode & 0o077:
        raise PermissionError('unsafe accounting backup key')
    return Fernet(KEY.read_bytes().strip())


def unpack(cipher, blob, fresh=False):
    if not 1 <= len(blob) <= LIMIT:
        raise ValueError('snapshot size')
    payload = cipher.decrypt(blob, ttl=600 if fresh else None)
    if not payload.startswith(MAGIC):
        raise ValueError('incorrect snapshot domain')
    return gzip.decompress(payload[len(MAGIC):])


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def accept(request):
    # No filenames, commands or SQL from the sender are executed on standby.
    blob = request['archive'].encode('ascii')
    cipher = box()
    sql = unpack(cipher, blob, fresh=True)
    if b'CREATE TABLE' not in sql or b'_job_table' not in sql:
        raise ValueError('incomplete dump')
    stamp = cipher.extract_timestamp(blob)
    ROOT.mkdir(mode=0o700, exist_ok=True)
    path = ROOT / ('acct-%d.enc' % stamp)
    save(path, blob)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != hashlib.sha256(blob).hexdigest():
        raise IOError('backup verification failed')
    # Keep 24 hours of quarter-hourly copies plus one per day for one week.
    days = set()
    for old in sorted(ROOT.glob('acct-??????????.enc'), reverse=True):
        t = int(old.stem[5:])
        if t < stamp - 86400 and (t < stamp - 7*86400 or t//86400 in days):
            old.unlink()
        days.add(t//86400)
    return dict(sha256=digest, timestamp=stamp)


def backup():
    sys.path.insert(0, "/opt/lab-slurm/bin")
    import lab_controller_runtime as runtime
    if runtime.Runtime().local != runtime.PRIMARY:
        raise RuntimeError('backup must run on database host')
    sql = subprocess.check_output([
        '/usr/bin/mariadb-dump', '--no-defaults', '--protocol=socket',
        '--single-transaction', '--skip-lock-tables', '--quick', '--hex-blob',
        '--skip-comments', '--no-tablespaces', DB], timeout=80)
    blob = box().encrypt(MAGIC + gzip.compress(sql, compresslevel=3))
    if len(blob) > LIMIT:
        raise ValueError('snapshot exceeds transport limit')
    response = runtime.send('archive', '', archive=blob.decode('ascii'))
    if response.get('sha256') != hashlib.sha256(blob).hexdigest():
        raise RuntimeError('standby did not verify backup')
    print('standby verified', response['timestamp'], len(blob), response['sha256'])


def main():
    os.umask(0o077)
    if os.getuid() or os.geteuid():
        raise PermissionError('root required')
    if sys.argv[1:] == ['backup']:
        backup()
    elif sys.argv[1:2] == ['extract'] and len(sys.argv) == 4:
        # Offline recovery only. Never connect to a running database for import.
        sql = unpack(box(), Path(sys.argv[2]).read_bytes())
        with open(sys.argv[3], 'xb') as f:
            f.write(sql)
    else:
        raise SystemExit('backup | extract ENCRYPTED_FILE NEW_SQL_FILE')


if __name__ == '__main__':
    main()
