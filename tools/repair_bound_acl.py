"""Offline storage-local permissions maintenance. Dry run by default."""

import argparse
from collections import Counter
import errno
import json
import os
from pathlib import Path
import stat
import sys
import time

sys.path.insert(0, '/usr/libexec')
import lab_storage_acl as service

raw = Path('/run/lab-share-guard') / service.POOL / 'raw'
users = json.loads(service.route.BINDINGS.read_bytes())['users']


def attribute(fd, key):
    try:
        return os.getxattr(fd, key)
    except OSError as error:
        if error.errno != errno.ENODATA:
            raise
        return None


def persist(fd, rel, owner, st, key, old, new):
    target = fd if stat.S_ISDIR(st.st_mode) else '/proc/self/fd/%d' % fd
    path = Path(os.readlink('/proc/self/fd/%d' % fd))
    if path != raw / owner / rel or attribute(target, key) != old:
        raise RuntimeError('entry changed before ACL update')
    current = os.fstat(fd)
    if (st.st_uid, st.st_gid, st.st_nlink, st.st_mode & 0o7007) != (
        current.st_uid,
        current.st_gid,
        current.st_nlink,
        current.st_mode & 0o7007,
    ):
        raise RuntimeError('entry metadata changed')
    record = [
        owner,
        rel,
        st.st_dev,
        st.st_ino,
        st.st_uid,
        st.st_gid,
        key,
        old.hex() if old else None,
        new.hex(),
        stat.S_IMODE(st.st_mode),
    ]
    journal.write(json.dumps(record) + '\n')
    journal.flush()
    os.fsync(journal.fileno())
    os.setxattr(target, key, new)
    if attribute(target, key) != new:
        raise RuntimeError('unexpected ACL after update')


def rollback(path):
    stats = Counter()
    with path.open() as stream:
        for line in stream:
            owner, rel, dev, ino, uid, gid, key, old, new, mode = json.loads(line)
            if (
                owner not in users
                or not service.route.name(owner)
                or key not in (service.ACCESS, service.DEFAULT)
            ):
                raise ValueError()
            fd = os.open(raw / owner, service.DIR)
            try:
                if not service.guarded_ids(owner, fd, {x['uid'] for x in users[owner].values()}):
                    raise ValueError()
                for item in rel.split('/'):
                    if item in ('', '.', '..'):
                        raise ValueError()
                    child, st = service.opened(fd, item, dev)
                    os.close(fd)
                    fd = child
                t = fd if stat.S_ISDIR(st.st_mode) else '/proc/self/fd/%d' % fd
                if (
                    (st.st_dev, st.st_ino, st.st_uid, st.st_gid) != (dev, ino, uid, gid)
                    or (not stat.S_ISDIR(st.st_mode) and st.st_nlink != 1)
                    or attribute(t, key) != bytes.fromhex(new)
                ):
                    stats['skipped'] += 1
                    continue
                if old:
                    os.setxattr(t, key, bytes.fromhex(old))
                else:
                    os.removexattr(t, key)
                    os.chmod(t, mode)
                stats['restored'] += 1
            except FileNotFoundError:
                stats['missing'] += 1
            finally:
                os.close(fd)
    return stats


def walk(fd, rel, owner, ids, dev, stats, stage):
    try:
        st = os.fstat(fd)
        directory = stat.S_ISDIR(st.st_mode)
        if (
            st.st_dev != dev
            or st.st_uid not in ids
            or (
                not directory
                and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_mode & 0o6000)
            )
        ):
            stats['excluded'] += 1
            return
        need = (
            (7 if rel.startswith('projects/') and rel.count('/') == 1 else 5)
            if directory
            else 4 | (st.st_mode >> 6 & 1)
        )
        need &= st.st_mode >> 6 & 7
        stats['dirs' if directory else 'files'] += 1
        if need:
            stage(fd, rel, owner, st, directory, need, ids, stats)
        if not directory:
            return
        with os.scandir(fd) as entries:
            for e in entries:
                if (
                    e.name.startswith('.')
                    or e.name in ('__pycache__', 'node_modules', 'cache', 'wandb')
                    or e.is_symlink()
                ):
                    stats['ignored'] += 1
                    continue
                try:
                    sub, meta = service.opened(fd, e.name, dev)
                except (FileNotFoundError, ValueError):
                    stats['excluded'] += 1
                    continue
                try:
                    walk(sub, rel + '/' + e.name, owner, ids, dev, stats, stage)
                finally:
                    os.close(sub)
    except OSError as exc:
        stats['errno_' + str(exc.errno)] += 1


def scan(stage):
    stats = Counter()
    for owner, rows in sorted(users.items()):
        ids = {entry['uid'] for entry in rows.values()}
        if len(ids) < 2:
            continue
        root = os.open(raw / owner, service.DIR)
        try:
            if set(service.guarded_ids(owner, root, ids)) != ids:
                raise ValueError('incomplete guard')
            dev = os.fstat(root).st_dev
            for section in ('projects', 'envs'):
                try:
                    d, st = service.opened(root, section, dev)
                except (FileNotFoundError, ValueError):
                    continue
                try:
                    if not stat.S_ISDIR(st.st_mode) or st.st_uid not in ids:
                        continue
                    stage(d, section, owner, st, True, 5, ids, stats)
                    with os.scandir(d) as entries:
                        for e in entries:
                            if not e.is_dir(follow_symlinks=False) or e.name.startswith('.'):
                                continue
                            sub, st = service.opened(d, e.name, dev)
                            try:
                                if st.st_uid not in ids:
                                    continue
                                stats[section] += 1
                                if section == 'projects':
                                    walk(sub, section + '/' + e.name, owner, ids, dev, stats, stage)
                                else:
                                    stage(
                                        sub, section + '/' + e.name, owner, st, True, 5, ids, stats
                                    )
                                    try:
                                        b, bst = service.opened(sub, 'bin', dev)
                                    except (FileNotFoundError, ValueError):
                                        continue
                                    try:
                                        if stat.S_ISDIR(bst.st_mode) and bst.st_uid in ids:
                                            stage(
                                                b,
                                                section + '/' + e.name + '/bin',
                                                owner,
                                                bst,
                                                True,
                                                5,
                                                ids,
                                                stats,
                                            )
                                    finally:
                                        os.close(b)
                            finally:
                                os.close(sub)
                finally:
                    os.close(d)
        finally:
            os.close(root)
    return stats


def plan(fd, rel, owner, st, directory, need, ids, stats):
    need &= (st.st_mode >> 6) & 7
    target = fd if directory else '/proc/self/fd/%d' % fd
    for key in [service.ACCESS, service.DEFAULT] if directory else [service.ACCESS]:
        default = key == service.DEFAULT
        try:
            old = os.getxattr(target, key)
        except OSError as e:
            if e.errno != errno.ENODATA:
                raise
            if default:
                continue
            old = None
        new = service.bound_acl(old, st.st_mode, None if default else st.st_uid, ids, need)
        if new != old:
            stats['default' if default else 'dir_change' if directory else 'file_change'] += 1

            if journal is not None:
                persist(fd, rel, owner, st, key, old, new)


if __name__ == '__main__':
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    opts = parser.add_mutually_exclusive_group()
    opts.add_argument('--apply', action='store_true')
    opts.add_argument('--rollback', type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or not any(
        row.split()[4] == str(raw) and ' - ext4 ' in row
        for row in Path('/proc/self/mountinfo').read_text().splitlines()
    ):
        raise SystemExit('A verified local storage host is required')
    os.umask(0o077)
    folder = Path('/var/backups/lab-slurm/bound-access')
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = folder.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid or st.st_mode & 0o077:
        raise SystemExit('Unsafe backup directory')
    with (folder / 'lock').open('a') as lock, (raw.parent.parent / 'lock').open('a') as gate_lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(gate_lock, fcntl.LOCK_SH)
        if users != json.loads(service.route.BINDINGS.read_bytes())['users']:
            raise ValueError('Bindings changed')
        if args.rollback:
            backup = args.rollback
            if (
                backup.parent != folder
                or backup.is_symlink()
                or backup.stat().st_uid
                or backup.stat().st_mode & 0o077
            ):
                raise ValueError('Untrusted backup')
            print(rollback(backup))
        elif args.apply:
            backup = folder / ('acl-%d.jsonl' % time.time_ns())
            print('Backup', backup, flush=True)
            with backup.open('x') as journal:
                print(scan(plan))
        else:
            journal = None
            print(scan(plan))
