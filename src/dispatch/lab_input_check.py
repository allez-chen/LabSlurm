"""Check individual training dependencies. No directory walks, content reads or ACL changes."""

import hashlib
import json
import os
import re
import stat

MARKER = "LAB_INPUT_FILES_V1"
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
    if raw is None:
        return
    from lab_output_check import MPS_UID

    if os.getresuid() != (MPS_UID,) * 3:
        raise PermissionError("MPS identity mismatch")
    reason, _ = probe(json.loads(raw), mps=True)
    if reason != 'ok':
        raise PermissionError("Required input missing or unreadable at launch (" + reason + ")")
