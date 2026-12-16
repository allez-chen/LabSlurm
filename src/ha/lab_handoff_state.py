"""Final StateSaveLocation transfer for a *fenced*, stopped controller pair.

The caller serializes handoffs and verifies both service fences, the SSH peer
and the transaction. This module never starts/stops services or changes roles.
The live replication format contains regular files only. Include directories
separately so even empty Slurm hash buckets survive an offline transfer.
"""

import base64
import ctypes
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tarfile
import tempfile

import lab_ha_role as role

_PROTOCOL = 1
_MAX_ARCHIVE = 64 * 1024**2
_MAX_UNPACKED = 512 * 1024**2
_MAX_ENTRIES = 65536
_REQUIRED = {"job_state", "node_state", "part_state", "assoc_mgr_state"}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _transient(name):
    return name.endswith(".new") or name.startswith((".sync.", ".stage_ctld."))


def _check_path(name):
    _require(isinstance(name, str) and 0 < len(name) <= 255, "invalid state path")
    _require(
        all(s not in ("", ".", "..") and not _transient(s) for s in name.split("/"))
        and all(32 <= ord(c) < 127 for c in name),
        "unsafe state path",
    )


def _stamp(st):
    return (
        st.st_dev,
        st.st_ino,
        st.st_mode,
        st.st_uid,
        st.st_gid,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
    )


def _inventory(root):
    """A metadata fence, including the root and the entries of every subdirectory."""
    device = root.stat().st_dev
    rows = {}

    def fail(error):
        raise error

    for top, dirs, files, fd in os.fwalk(root, onerror=fail, follow_symlinks=False):
        dirs[:] = sorted(name for name in dirs if not _transient(name))
        prefix = Path(top).relative_to(root)
        name = prefix.as_posix()
        current = _stamp(os.fstat(fd))
        if name == ".":
            rows[name] = current
        _require(rows.get(name) == current, "directory changed during traversal")
        for child in dirs + sorted(files):
            if _transient(child):
                continue
            path = (prefix / child).as_posix()
            _check_path(path)
            meta = os.stat(child, dir_fd=fd, follow_symlinks=False)
            _require(meta.st_dev == device, "unexpected mount in controller state")
            _require(
                stat.S_ISDIR(meta.st_mode) or (stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1),
                "non-regular or linked controller state",
            )
            rows[path] = _stamp(meta)
            _require(len(rows) <= _MAX_ENTRIES + 1, "too many controller entries")
    _require("." in rows, "missing state root")
    return rows


def _digest(stream):
    total = 0
    sha = hashlib.sha256()
    for chunk in iter(lambda: stream.read(128 * 1024), b""):
        total += len(chunk)
        sha.update(chunk)
    return total, sha.hexdigest()


def _manifest(files, dirs):
    _require(len(files) + len(dirs) <= _MAX_ENTRIES, "too many controller entries")
    _require(_REQUIRED <= files.keys() and all(files[k][0] for k in _REQUIRED), "missing core state")
    _require(not files.keys() & set(dirs), "controller path type mismatch")
    directory_set = set(dirs) | {"."}
    for name in list(files) + dirs:
        _require(str(Path(name).parent) in directory_set, "missing parent in state manifest")
    data = json.dumps([files, dirs], sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def _scan(root, archive=None, durable=False):
    """Hash and optionally serialize every persistent file; reject a changing tree."""
    before = _inventory(root)
    files, dirs = {}, []
    total = 0
    for name, stamp in sorted(before.items()):
        if stat.S_ISDIR(stamp[2]):
            if name != ".":
                dirs.append(name)
            continue
        total += stamp[5]
        _require(total <= _MAX_UNPACKED, "controller state too large")
        # Match role.install's policy: no special mode bits or group/other writes.
        mode = stamp[2] & 0o755
        fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            _require(_stamp(os.fstat(fd)) == stamp, "state file replaced before read")
            length, digest = _digest(stream)
            _require(length == stamp[5], "state file changed size")
            files[name] = (length, mode, digest)
            if archive is not None:
                stream.seek(0)
                info = tarfile.TarInfo(name)
                info.size, info.mode = length, mode
                archive.addfile(info, stream)
            if durable:
                os.fsync(fd)
            _require(_stamp(os.fstat(fd)) == stamp, "state file changed during read")
    if durable:
        for name in reversed(["."] + dirs):
            _flush(root / name)
    _require(before == _inventory(root), "controller tree changed during read")
    return _manifest(files, dirs), dirs, len(files), before


def _flush(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pack():
    root = role.STATE.parent.resolve(strict=True)
    data = io.BytesIO()
    with gzip.GzipFile(fileobj=data, mode="wb", mtime=0, compresslevel=3) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            manifest, dirs, count, before = _scan(root, archive)
    raw = data.getvalue()
    _require(len(raw) <= _MAX_ARCHIVE, "compressed state too large")
    digest = hashlib.sha256(raw).hexdigest()
    version = role.validate(raw, digest, root / "job_state")
    _require(
        root == role.STATE.parent.resolve(strict=True) and before == _inventory(root), "source drift"
    )
    return dict(
        protocol=_PROTOCOL,
        ctld_tar_gz=base64.b64encode(raw).decode("ascii"),
        ctld_sha256=digest,
        ctld_files=count,
        ctld_version=list(version),
        ctld_manifest=manifest,
        ctld_dirs=dirs,
    )


def _decode(payload):
    _require(isinstance(payload, dict) and payload.get("protocol") == _PROTOCOL, "bad handoff protocol")
    encoded = payload.get("ctld_tar_gz")
    _require(isinstance(encoded, str) and len(encoded) <= 4 * ((_MAX_ARCHIVE + 2) // 3), "bad size")
    raw = base64.b64decode(encoded, validate=True)
    digest = hashlib.sha256(raw).hexdigest()
    _require(
        len(raw) <= _MAX_ARCHIVE and digest == payload.get("ctld_sha256"), "archive digest mismatch"
    )
    dirs = payload.get("ctld_dirs")
    _require(isinstance(dirs, list) and len(dirs) <= _MAX_ENTRIES, "invalid directories")
    for name in dirs:
        _check_path(name)
    _require(dirs == sorted(set(dirs)), "ambiguous directory list")
    # Bound decompression *before* the existing Slurm-specific validator runs.
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
        remaining = _MAX_UNPACKED + _MAX_ENTRIES * 1024 + 10240
        while True:
            block = stream.read(128 * 1024)
            if not block:
                break
            remaining -= len(block)
            _require(remaining >= 0, "uncompressed archive too large")
    files, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for info in archive:
            _check_path(info.name)
            _require(
                info.type == tarfile.REGTYPE
                and not info.pax_headers
                and info.name not in files
                and not info.mode & ~0o755
                and info.size >= 0,
                "invalid controller archive entry",
            )
            total += info.size
            _require(len(files) < _MAX_ENTRIES and total <= _MAX_UNPACKED, "controller state too large")
            with archive.extractfile(info) as stream:
                size, sha = _digest(stream)
            _require(size == info.size, "incomplete controller archive")
            files[info.name] = (size, info.mode, sha)
    manifest = _manifest(files, dirs)
    _require(manifest == payload.get("ctld_manifest"), "manifest mismatch")
    _require(len(files) == payload.get("ctld_files"), "file count mismatch")
    return raw, digest, manifest, dirs


def _exchange(stage, root):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(stage), -100, os.fsencode(root), 2) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def install(payload):
    """Validate, stage and durably publish. A repeated receipt does not rewrite state."""
    raw, digest, expected, dirs = _decode(payload)
    root = role.STATE.parent.resolve(strict=True)
    previous, _, _, frozen = _scan(root)
    version = role.validate(raw, digest, root / "job_state")
    _require(list(version) == payload.get("ctld_version"), "checkpoint version mismatch")
    receipt = dict(
        ok=True,
        ctld_sha256=digest,
        ctld_files=payload["ctld_files"],
        ctld_version=list(version),
        ctld_manifest=expected,
        changed=previous != expected,
    )
    if previous == expected:
        _require(_scan(root, durable=True)[0] == expected, "state drift during retry")
        _flush(root.parent)
        return receipt

    # Retain the complete old tree until both archive installation and readback succeed.
    stage = Path(tempfile.mkdtemp(prefix=".stage_ctld.", dir=root.parent))
    published = False
    try:
        _require(role.install(raw, digest, stage) == version, "staged version mismatch")
        owner = stage.stat()
        for name in dirs:
            folder = stage / name
            if not folder.exists():
                folder.mkdir(mode=0o750)
                os.chown(folder, owner.st_uid, owner.st_gid)
                os.chmod(folder, 0o750)
        _require(_scan(stage, durable=True)[0] == expected, "staged readback failed")
        _require(
            root == role.STATE.parent.resolve(strict=True) and _inventory(root) == frozen,
            "receiver drift",
        )
        _exchange(stage, root)
        published = True
        _flush(root.parent)
        _require(
            root == role.STATE.parent.resolve(strict=True) and _scan(root)[0] == expected,
            "published readback failed",
        )
    finally:
        # On post-publish failure leave the previous tree intact for operator recovery.
        if not published:
            shutil.rmtree(stage)
    shutil.rmtree(stage)
    return receipt
