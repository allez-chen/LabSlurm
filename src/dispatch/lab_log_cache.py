"""Per-process append-only log spool. Runs only as the final training identity."""
import atexit
from collections import Counter
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import threading
import weakref

BASE = Path('/var/tmp')
RESERVE = 20 * 1024**3
RUNTIME_RESERVE = 10 * 1024**3
INTERVAL = 30
BLOCK = 1024**2
NAME = re.compile(r'(?:events\.out\.tfevents\.[^/]+|run-[^/]+\.wandb)')
SHARED = (Path('/shared/users'), Path('/shared_pools'))
_session = None
_lock = threading.RLock()
_signals_installed = False


def local_ready():
    fs = os.statvfs(BASE)
    if fs.f_bavail * fs.f_frsize < RESERVE:
        return False
    dev = BASE.stat().st_dev
    device = Path('/sys/dev/block', f'{os.major(dev)}:{os.minor(dev)}').resolve(strict=True)
    if (device / 'partition').exists():
        device = device.parent
    return (device / 'queue/rotational').read_text().strip() == '0'


def runtime_space_ok():
    try:
        fs = os.statvfs(BASE)
        return fs.f_bavail * fs.f_frsize >= RUNTIME_RESERVE
    except OSError:
        return False


def shared(directory):
    return any(root == directory or root in directory.parents for root in SHARED)


def regular(fd):
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError('unsafe log file')
    return st


def nfs_identity(fd, target):
    """Stable backend, export, mount root and resolved path across NFS remounts."""
    st = os.fstat(fd)
    if os.major(st.st_dev):
        return None
    dev = '0:%d' % os.minor(st.st_dev)
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        fields = left.split()
        fs, export = right.split()[:2]
        if fields[2] == dev and fs in ('nfs', 'nfs4'):
            resolved = target.resolve(strict=True)
            if Path(fields[4].replace(r'\040', ' ')) in resolved.parents:
                return [fs, export, fields[3], str(resolved)]
    return None


def reserve(folder, target):
    """Claim a fresh file. Never adopt an old log or replace a checkpoint."""
    if not shared(target.parent) or not NAME.fullmatch(target.name):
        raise ValueError('not a shared event stream')
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(target, flags, 0o640)
    try:
        st = regular(fd)
        record = [str(target), st.st_dev, st.st_ino]
        backend = nfs_identity(fd, target)
        if backend:
            record.append(backend)
        tmp = folder / 'target.tmp'
        tmp.write_text(json.dumps(record))
        tmp.replace(folder / 'target.json')
    finally:
        os.close(fd)


class ReviewRequired(ValueError):
    """A stream cannot be reconciled with its original destination."""


def recovery_reason(exc):
    if isinstance(exc, ReviewRequired):
        return 'review_' + str(exc)
    if isinstance(exc, OSError):
        return errno.errorcode.get(exc.errno, 'io_error')
    if isinstance(exc, (TypeError, ValueError)):
        return 'invalid_metadata'
    return 'unverified_stream'


def compare(src, dst, size):
    for offset in range(0, size, BLOCK):
        n = min(size - offset, BLOCK)
        data = os.pread(src, n, offset)
        if len(data) != n or os.pread(dst, n, offset) != data:
            raise ReviewRequired('prefix_mismatch')


def copy_tail(folder, known=None, final=False, owner=None):
    """Advance only our reserved inode. Recheck the full prefix on recovery."""
    target, dev, ino, *backend = json.loads((folder / 'target.json').read_bytes())
    target = Path(target)
    try:
        parent = target.parent.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ReviewRequired('target_parent_missing') from exc
    if not NAME.fullmatch(target.name) or not shared(parent):
        raise ValueError('unexpected log destination')
    if owner is not None:
        if (not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9._-]*', owner)
                or not any(root / '.access' / owner / 'files' in (parent, *parent.parents)
                           for root in (Path('/shared/users'), *(
                               Path('/shared_pools') / pool / 'users'
                               for pool in ('p_5090', 'p_pro6000', 'p_ada'))))):
            raise ReviewRequired('owner_mismatch')
    source = folder / target.name
    flags = os.O_NOFOLLOW | os.O_NONBLOCK

    def open_destination(mode):
        try:
            return os.open(target, flags | mode)
        except FileNotFoundError as exc:
            raise ReviewRequired('target_missing') from exc

    def verify_destination(fd):
        st = regular(fd)
        if st.st_ino != ino:
            raise ReviewRequired('target_inode_changed')
        if st.st_dev != dev:
            if not (final and known is None and len(backend) == 1 and backend[0]
                    and backend[0] == nfs_identity(fd, target)):
                raise ReviewRequired('target_device_changed')
        return st

    try:
        src = os.open(source, flags | os.O_RDONLY)
    except FileNotFoundError:
        # The writer never opened its stream. Discard metadata only, and
        # only on a verified orphan pass with an untouched empty destination.
        if not final or known is not None or list(folder.iterdir()) != [folder / 'target.json']:
            raise
        dst = open_destination(os.O_RDONLY)
        try:
            if verify_destination(dst).st_size:
                raise ReviewRequired('source_missing')
        finally:
            os.close(dst)
        (folder / 'target.json').unlink()
        folder.rmdir()
        return 0
    try:
        size = regular(src).st_size
        if size == known and not final:
            return size
        dst = open_destination(os.O_RDWR | os.O_APPEND)
        try:
            st = verify_destination(dst)
            if st.st_size > size:
                raise ReviewRequired('destination_longer')
            pos = st.st_size
            if known is not None and pos < known:
                raise ValueError('destination shrank')
            if known != pos:
                compare(src, dst, pos)
            while pos < size:
                chunk = os.pread(src, min(BLOCK, size - pos), pos)
                if not chunk or regular(dst).st_size != pos:
                    raise ValueError('concurrent log modification')
                written = os.write(dst, chunk)
                if written <= 0:
                    raise OSError('short log write')
                pos += written
            os.fsync(dst)
            if final:
                compare(src, dst, size)
                if (
                    regular(src).st_size != size
                    or regular(dst).st_size != size
                    or not os.path.samestat(os.stat(target, follow_symlinks=False), st)
                ):
                    raise ValueError('log changed during final verification')
        finally:
            os.close(dst)
    finally:
        os.close(src)
    if final:
        source.unlink()
        (folder / 'target.json').unlink()
        folder.rmdir()
    return size


def sync(root, offsets, final, owner=None, reasons=None):
    failed = False
    for folder in root.glob('stream-*'):
        if folder.is_symlink() or not (folder / 'target.json').is_file():
            if reasons is not None:
                reasons['invalid_metadata'] += 1
            continue
        try:
            offsets[folder] = copy_tail(folder, offsets.get(folder), final, owner)
        except (OSError, ValueError, TypeError) as exc:
            failed = True
            if reasons is not None:
                reasons[recovery_reason(exc)] += 1
            else:
                print(f'[lab-log] retained {folder}: {type(exc).__name__}', file=sys.stderr)
    return not failed


class Spool:
    def __init__(self, job):
        self.pid = os.getpid()
        self.root = Path(tempfile.mkdtemp(prefix=f'lab-log-{job}-', dir=BASE))
        self.lease = (self.root / 'lock').open('xb')
        fcntl.flock(self.lease, fcntl.LOCK_EX)
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.flushed = threading.Event()
        self.requested = self.completed = 0
        self.signalling = False
        self.finish_lock = threading.Lock()
        self.finished = False
        self.wandb = {}
        self.writers = weakref.WeakSet()
        self.can_remove = True
        self.thread = threading.Thread(target=self.run, daemon=True, name='lab-log-sync')
        self.thread.start()
        print(f'[lab-log] {self.root} -> shared, every {INTERVAL}s', file=sys.stderr)

    def folder(self):
        return Path(tempfile.mkdtemp(prefix='stream-', dir=self.root))

    def run(self):
        offsets = {}
        while not self.stop.is_set():
            self.wake.wait(INTERVAL)
            self.wake.clear()
            if not self.stop.is_set():
                generation = self.requested
                sync(self.root, offsets, False)
                self.completed = generation
                self.flushed.set()
        # A separate W&B writer can outlive this interpreter. Only the
        # inactive-job recovery service may unlink its transaction stream.
        sync(self.root, offsets, self.can_remove and not self.wandb)

    def request_flush(self, wait=False):
        # Never close a writer from a handler that interrupted that writer.
        self.can_remove = False
        if self.signalling or self.finished:
            return
        self.signalling = True
        try:
            self.requested += 1
            generation = self.requested
            self.flushed.clear()
            self.wake.set()
            if wait:
                import time
                deadline = time.monotonic() + 2
                while self.completed < generation and time.monotonic() < deadline:
                    self.flushed.clear()
                    if self.completed < generation:
                        self.flushed.wait(timeout=max(0, deadline-time.monotonic()))
        finally:
            self.signalling = False

    def finish(self):
        with self.finish_lock:
            if self.finished:
                return
            self.finished = True
            for writer in list(self.writers):
                try:
                    writer.close()
                except Exception as exc:
                    self.can_remove = False
                    print(f'[lab-log] writer close failed: {type(exc).__name__}', file=sys.stderr)
            self.stop.set()
            self.wake.set()
            self.thread.join(timeout=30)
            if not self.thread.is_alive():
                self.lease.close()
                if self.root.exists() and list(self.root.iterdir()) == [self.root / 'lock']:
                    (self.root / 'lock').unlink()
                    self.root.rmdir()
                    return
            print(f'[lab-log] pending local recovery: {self.root}', file=sys.stderr)


def session():
    global _session
    with _lock:
        if _session is not None and _session.pid == os.getpid():
            if not runtime_space_ok():
                return None
            return _session
        if not local_ready():
            print('[lab-log] no eligible local SSD, using original path', file=sys.stderr)
            return None
        _session = Spool(os.environ['SLURM_JOB_ID'])
        return _session


def finish():
    if _session and _session.pid == os.getpid():
        _session.finish()


def recover(root, owner=None, reasons=None):
    root = Path(root).absolute()
    meta = root.lstat()
    if (
        root.parent != BASE
        or not re.fullmatch(r'lab-log-\d+-[a-z0-9_]+', root.name)
        or not stat.S_ISDIR(meta.st_mode)
        or meta.st_uid != os.geteuid()
        or meta.st_mode & 0o077
        or os.geteuid() == 0
    ):
        raise ValueError('private spool directory required')
    with (root / 'lock').open('rb') as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        complete = sync(root, {}, True, owner, reasons)
        if any(p.name != 'lock' and not p.name.startswith('stream-') for p in root.iterdir()):
            if reasons is not None:
                reasons['unexpected_entry'] += 1
            complete = False
        if not complete or any(p.name != 'lock' for p in root.iterdir()):
            raise RuntimeError('retained unverified streams')
        (root / 'lock').unlink()
        root.rmdir()


def stage(path, kind):
    """Only stage new, dedicated writer files, never the containing run directory."""
    if not isinstance(path, (str, Path)) or '://' in str(path):
        return path
    try:
        raw = Path(path)
        if not NAME.fullmatch(raw.name) or '..' in raw.parts:
            return path
        target = raw.parent.resolve(strict=True) / raw.name
        if not shared(target.parent):
            return path
        with _lock:
            if kind == 'wandb' and _session and target in _session.wandb:
                return str(_session.wandb[target])
            if os.path.lexists(target):
                return path
            spool = session()
            if spool is None:
                return path
            folder = spool.folder()
            try:
                reserve(folder, target)
            except Exception:
                if not any(folder.iterdir()):
                    folder.rmdir()
                raise
            local = folder / raw.name
            if kind == 'wandb':
                spool.wandb[target] = local
            return str(local)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'[lab-log] using original path: {type(exc).__name__}', file=sys.stderr)
        return path


class Proxy:
    """Override one module-local attribute without changing global TensorFlow I/O."""

    def __init__(self, original, **fields):
        self._original = original
        vars(self).update(fields)

    def __getattr__(self, key):
        return getattr(self._original, key)


def tensorboard(module):
    backend = module.tf
    gfile = backend.io.gfile

    def open_event(path, mode='r', *args, **kwargs):
        if mode == 'wb' and Path(path).name.startswith('events.out.tfevents.'):
            path = stage(path, 'tensorboard')
        return gfile.GFile(path, mode, *args, **kwargs)

    module.tf = Proxy(backend, io=Proxy(backend.io, gfile=Proxy(gfile, GFile=open_event)))
    cls = module.EventFileWriter
    init = cls.__init__

    def start(writer, *args, **kwargs):
        init(writer, *args, **kwargs)
        if _session:
            _session.writers.add(writer)

    cls.__init__ = start


def wandb(module):
    # Only redirect the backend transaction stream. Preserve run.dir, latest-run,
    # files, artifacts, resume settings and all application checkpoint paths.
    cls = module.Settings
    original = cls.to_proto

    def serialize(settings, *args, **kwargs):
        proto = original(settings, *args, **kwargs)
        sync = getattr(proto, 'sync_file', None)
        name = getattr(sync, 'value', '')
        if (
            name
            and Path(name).name.startswith('run-')
            and name.endswith('.wandb')
            and getattr(settings, 'resume', None) in (None, False, 'never')
            and not getattr(settings, 'resume_from', None)
            and not getattr(settings, 'fork_from', None)
        ):
            sync.value = stage(name, 'wandb')
        return proto

    cls.to_proto = serialize


def attach(module):
    try:
        if module.__name__ == 'wandb.sdk.wandb_settings':
            wandb(module)
        else:
            tensorboard(module)
    except (AttributeError, ImportError, TypeError) as exc:
        print(f'[lab-log] unsupported writer: {type(exc).__name__}', file=sys.stderr)


def reset_after_fork():
    global _session, _lock
    if _session is not None:
        # Closing the child's duplicate leaves the parent's flock intact.
        _session.lease.close()
    _session = None
    _lock = threading.RLock()


def _install_signal_flush():
    global _signals_installed
    if _signals_installed or threading.current_thread() is not threading.main_thread():
        return
    _signals_installed = True
    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            prev = signal.getsignal(sig)
        except ValueError:
            continue
        if prev == signal.SIG_IGN:
            continue

        def _make_handler(previous):
            def _handle(signum, frame):
                spool = _session
                if spool and spool.pid == os.getpid():
                    spool.can_remove = False
                if callable(previous):
                    try:
                        return previous(signum, frame)
                    finally:
                        if spool and spool.pid == os.getpid():
                            spool.request_flush()
                if spool and spool.pid == os.getpid():
                    spool.request_flush(wait=True)
                signal.signal(signum, signal.SIG_DFL)
                os.kill(os.getpid(), signum)

            return _handle

        try:
            signal.signal(sig, _make_handler(prev))
        except (OSError, ValueError):
            pass


def install():
    atexit.register(finish)
    _install_signal_flush()
    os.register_at_fork(after_in_child=reset_after_fork)


def recovery_cli(root, owner=None):
    # Report only fixed categories and counts. Never write user paths to the journal.
    reasons = Counter()
    try:
        recover(root, owner, reasons)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        if not reasons or not isinstance(exc, RuntimeError):
            reasons[recovery_reason(exc)] += 1
        match = re.fullmatch(r'lab-log-([0-9]{1,9})-[a-z0-9_]+', Path(root).name)
        print(json.dumps(dict(kind='log', job=match[1] if match else None,
                              retained_reasons=reasons)), flush=True)
        # The privileged janitor distinguishes a review hold from an I/O failure.
        return 78 if all(key.startswith('review_') for key in reasons) else 1
    return 0


if __name__ == '__main__':
    if len(sys.argv) not in (3, 4) or sys.argv[1] != '--recover':
        raise SystemExit('usage: lab_log_cache.py --recover /var/tmp/lab-log-JOB-RANDOM')
    sys.exit(recovery_cli(sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else None))
