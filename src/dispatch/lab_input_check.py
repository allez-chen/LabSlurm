"""Check individual training dependencies. No directory walks, content reads or ACL changes."""

import hashlib
import json
import os
import re
import stat

MARKER = "LAB_INPUT_FILES_V1"
DIRECTORIES = "LAB_INPUT_DIRS_V1"
MAX_FILES = 32
MAX_BYTES = 16384
# Values for these switches are input files, not output paths. Ambiguous
# checkpoint/config arguments are inferred only when they look like filenames.
_FILE = {
    "input-file",
    "data-file",
    "dataset-file",
    "offline-bank",
    "bank-file",
    "motion-file",
    "checkpoint-file",
    "weights-file",
    "config-file",
}
_PATH = {
    "checkpoint",
    "ckpt",
    "resume",
    "load",
    "load-checkpoint",
    "resume-from",
    "pretrained",
    "pretrained-model",
    "weights",
    "config",
    "input",
    "dataset",
    "bank",
    "data",
    "expert-data",
    "offline-bank-path",
}
_SUFFIX = (
    ".pt",
    ".pth",
    ".ckpt",
    ".safetensors",
    ".npz",
    ".npy",
    ".onnx",
    ".pkl",
    ".h5",
    ".hdf5",
    ".parquet",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
)


def validate(files):
    if (
        not isinstance(files, list)
        or len(files) > MAX_FILES
        or any(
            not isinstance(p, str) or not os.path.isabs(p) or re.search(r'[\x00-\x1f\x7f]', p)
            for p in files
        )
        or len(json.dumps(files)) > MAX_BYTES
    ):
        raise ValueError("Use up to 32 absolute input filenames (16 KiB encoded total).")
    return files


def collect(declared, cmd, infer):
    """Return exact filenames and safe diagnostic labels. No shell/config evaluation."""
    names = {}
    for i, p in enumerate(declared, 1):
        if not p or p == '-' or '://' in p:
            raise ValueError("--input-file expects a local or mounted regular file.")
        names.setdefault(os.path.join(os.getcwd(), p), f"--input-file #{i}")
    if infer:
        for i, arg in enumerate(cmd[1:], 1):
            flag, sep, value = arg.partition('=')
            if not flag.startswith('--'):
                continue
            key = flag[2:].replace('_', '-')
            if key not in _FILE | _PATH:
                continue
            if not sep:
                value = cmd[i + 1] if i + 1 < len(cmd) else ''
            if (
                not value
                or value.startswith(('-', '~', '@'))
                or '://' in value
                or any(c in value for c in '\n\r$*?[]{}%|;')
            ):
                continue
            if key in _PATH and not value.lower().endswith(_SUFFIX):
                continue
            names.setdefault(os.path.join(os.getcwd(), value), f"{flag} (argument {i})")
    return validate(list(names)), list(names.values())


def manifest(req):
    """Decode the sealed input categories without inspecting a filesystem as root."""
    import lab_edit

    prefix, env, _ = lab_edit.unwrap(req['cmd'])
    outputs = [prefix[i + 1] for i, v in enumerate(prefix) if v == '--out-dir']
    paths = req.get('storage_paths', [])
    if not isinstance(paths, list):
        raise ValueError('invalid dependency list')
    if 'required_file_count' not in req and env:
        flags = dict(item.split('=', 1) for item in env)
        # Early MPS envelopes carried types only in the launcher's arguments.
        files = validate(json.loads(flags.get(MARKER, '[]')))
        extra = [p for key in ('LAB_MPS_EXTRA_DIRS', 'LAB_MPS_SHARED_READ')
                 for p in flags.get(key, '').split(':') if p]
        return files, extra, False
    if not paths and 'required_file_count' not in req:
        return [], [], False
    if paths[:len(outputs)] != outputs:
        raise ValueError('output prefix and dependency list disagree')
    rest = paths[len(outputs):]
    count = req.get('required_file_count', 0)
    if type(count) is not int or not 0 <= count <= len(rest):
        raise ValueError('invalid required file count')
    files = validate(rest[:count])
    extra = list(dict.fromkeys(rest[count:]))
    # Before the count was added, ordinary CUDA stored an untyped suffix.
    # Check every entry for readability without assuming it is a directory.
    typed = 'required_file_count' in req
    if len(extra) > (64 if typed else MAX_FILES + 64) or any(
            not isinstance(p, str) or not os.path.isabs(p) or '\0' in p for p in extra):
        raise ValueError('invalid dependency paths')
    return files, extra, typed


def extra_readable(paths, directories):
    for path in paths:
        try:
            mode = os.stat(path).st_mode
        except OSError:
            return False
        if stat.S_ISDIR(mode):
            if not os.access(path, os.R_OK | os.X_OK):
                return False
        elif directories or not stat.S_ISREG(mode) or probe([path])[0] != 'ok':
            return False
    return True


def check_launch(manifest_data, translate):
    """Run as the bound account, including jobs routed onto a whole GPU."""
    files, extra, typed = manifest_data
    reason, _ = probe([translate(p) for p in files])
    if reason != 'ok':
        raise PermissionError('Required input check failed (' + reason + ')')
    if not extra_readable([translate(p) for p in extra], typed):
        raise PermissionError('Required dependency missing or unreadable')


def probe(files, mps=False, expected=None):
    """Open only pinned regular files under the effective, unprivileged identity."""
    digest = hashlib.sha256()
    for i, path in enumerate(validate(files), 1):
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return f"input_type:{i}", None
                # Avoid a second path lookup or opening a substituted device/FIFO.
                readfd = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
                os.close(readfd)
                digest.update(f"{st.st_dev}:{st.st_ino}\n".encode())
            finally:
                os.close(fd)
        except FileNotFoundError:
            return f"input_missing:{i}", None
        except OSError:
            return f"{'mps_input' if mps else 'input_read'}:{i}", None
    stamp = digest.hexdigest()
    if expected is not None and expected != stamp:
        return "input_changed", None
    return "ok", stamp


def launch():
    raw = os.environ.pop(MARKER, None)
    directories = os.environ.pop(DIRECTORIES, None)
    if raw is None and directories is None:
        return
    from lab_output_check import MPS_UID

    if os.getresuid() != (MPS_UID,) * 3:
        raise PermissionError("MPS identity mismatch")
    if directories is not None:
        paths = json.loads(directories)
        if (not isinstance(paths, list) or len(paths) > 64
                or any(not isinstance(p, str) or not os.path.isabs(p) for p in paths)
                or not extra_readable(paths, True)):
            raise PermissionError("Required directory missing or unreadable at launch")
    reason, _ = probe(json.loads(raw) if raw is not None else [], mps=True)
    if reason != 'ok':
        raise PermissionError("Required input missing or unreadable at launch (" + reason + ")")
