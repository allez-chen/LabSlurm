"""Transfer just the lab's local usage ledger between fenced controllers.

The caller must freeze the billing writers on both machines throughout this
operation. This does not transfer SlurmDBD, QoS settings or the mail database.
A SQLite backup is self-contained. Do not copy an open WAL or overwrite a
newer local sample. A durable receipt identifies a retry between the two file
renames. No network or service-management code lives here.
"""

import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
import zlib

BASE = Path("/var/lib/lab-billing")
_DATABASE = "usage.db"
_LATEST = "latest.json"
# Local SQLite pages are distinct from compressed bytes on the SSH channel.
_LIMIT = 768 * 1024**2
_COMPRESSED_LIMIT = 96 * 1024**2
_SIDECAR_LIMIT = 128 * 1024**2
_BLOCK = 1024**2
_JSON_LIMIT = 4 * 1024**2
_RETENTION = 30 * 86400


def _require(condition, why):
    if not condition:
        raise ValueError(why)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(_BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _compress(path):
    digest = hashlib.sha256()
    compressor = zlib.compressobj(3)
    encoded = bytearray()
    total = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(_BLOCK), b""):
            total += len(block)
            _require(total <= _LIMIT, "ledger snapshot too large")
            digest.update(block)
            encoded.extend(compressor.compress(block))
            _require(len(encoded) <= _COMPRESSED_LIMIT, "compressed ledger too large")
    encoded.extend(compressor.flush())
    _require(len(encoded) <= _COMPRESSED_LIMIT, "compressed ledger too large")
    return base64.b64encode(encoded).decode("ascii"), digest.hexdigest()


def _expand(data, path):
    # Decode bounded base64 blocks. Reject both a second stream and trailing
    # padding/data. Write only to an uncommitted private staging directory.
    _require(0 < len(data) <= 4 * ((_COMPRESSED_LIMIT + 2) // 3)
             and len(data) % 4 == 0 and data.find("=") in (-1, len(data)-2, len(data)-1),
             "bad compressed ledger length")
    stream = zlib.decompressobj()
    digest = hashlib.sha256()
    total = compressed = 0
    with path.open("xb") as out:
        for offset in range(0, len(data), _BLOCK):
            part = base64.b64decode(data[offset:offset+_BLOCK], validate=True)
            compressed += len(part)
            _require(compressed <= _COMPRESSED_LIMIT, "compressed ledger too large")
            while part:
                chunk = stream.decompress(part, min(_BLOCK, _LIMIT-total+1))
                total += len(chunk)
                _require(total <= _LIMIT and not stream.unused_data, "invalid compressed ledger")
                digest.update(chunk)
                out.write(chunk)
                part = stream.unconsumed_tail
        _require(total > 0 and stream.eof and not stream.unused_data, "incomplete compressed ledger")
        out.flush()
        os.fchmod(out.fileno(), 0o644)
        os.fsync(out.fileno())
    return digest.hexdigest()


def _flush(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _put(path, data, mode):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())


def _private(path):
    st = path.lstat()
    _require(
        stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o077,
        "unsafe ledger directory",
    )


def _stamp(root, *, live=False):
    _private(root)
    # SQLite may create empty WAL/SHM files even for a read-only connection.
    # The SHM index is not persistent state. Track nonempty WAL data against
    # late commits, and never open a linked or foreign sidecar.
    out = []
    for suffix in ("-wal", "-shm", "-journal"):
        side = root / (_DATABASE + suffix)
        try:
            info = side.lstat()
        except FileNotFoundError:
            continue
        _require(live and suffix != "-journal", "busy SQLite sidecar")
        _require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.geteuid() and not info.st_mode & 0o022
            and info.st_size <= _SIDECAR_LIMIT,
            "unsafe SQLite sidecar",
        )
        if suffix == "-wal" and info.st_size:
            out.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    for key, limit in ((_DATABASE, _LIMIT), (_LATEST, _JSON_LIMIT)):
        info = (root / key).lstat()
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022
            and info.st_size > 0,
            "unsafe ledger file",
        )
        _require(info.st_size <= limit, key + " exceeds ledger size limit")
        out.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return out


def _db(root, writable=False, *, live=False):
    path = root / _DATABASE
    with path.open("rb") as stream:
        head = stream.read(20)
    _require(
        head[:16] == b"SQLite format 3\0"
        and (head[18:20] == b"\x01\x01" or (live and head[18:20] == b"\x02\x02")),
        "unsupported SQLite journal",
    )
    if head[18:20] == b"\x01\x01":
        _stamp(root)  # A rollback-mode database must have no WAL sidecars.
    mode = "rw" if writable else "ro"
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.3)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        if writable:
            db.execute("BEGIN EXCLUSIVE")
        else:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            _require(0 < pages * page_size <= _LIMIT, "ledger snapshot too large")
        return db
    except BaseException:
        db.close()
        raise


def _inspect(root):
    live = root == BASE
    before = _stamp(root, live=live)
    with closing(_db(root, live=live)) as db:
        _require(
            db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "SQLite integrity check failed"
        )
        _require(
            not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone(),
            "unexpected trigger",
        )
        state = json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
        ts = state["ts"]
        _require(type(ts) is int and 0 < ts <= time.time() + 5, "bad ledger timestamp")
        _require(db.execute("SELECT max(t) FROM samples").fetchone()[0] == ts, "inconsistent samples")
        for table in ("spans", "native_rates"):
            count, latest = db.execute("SELECT count(*),max(t) FROM " + table).fetchone()
            _require(not count or latest <= ts, "out-of-frame billing data")
            if table == "spans":
                rows = count
        db.execute("SELECT j,start,native_base,dt,base,factor,actual FROM priced_spans LIMIT 0")
        latest = (root / _LATEST).read_bytes()
    _require(before == _stamp(root, live=live), "ledger changed during inspection")
    return state, latest, rows


def _busy(code, remaining, total):
    # Connection.backup retries SQLITE_BUSY and SQLITE_LOCKED indefinitely
    # unless a progress callback cancels the operation.
    if code in (5, 6):
        raise RuntimeError("billing database is busy")


def _backup(target, *, live=True):
    before = _stamp(BASE, live=live)
    with closing(_db(BASE, live=live)) as source:
        if source.execute("PRAGMA journal_mode").fetchone() == ("wal",):
            # Checkpoint only a private copy. Changing journal mode advances
            # SQLite's change counter, so back it up again into an empty
            # database for the same receipt on re-export after installation.
            scratch = target / ".normalize"
            with closing(sqlite3.connect(scratch)) as normalized:
                source.backup(normalized, pages=-1, progress=_busy)
                _require(normalized.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                         "cannot normalize billing snapshot")
                with closing(sqlite3.connect(target / _DATABASE)) as copy:
                    normalized.backup(copy, pages=-1, progress=_busy)
            scratch.unlink()
        else:
            with closing(sqlite3.connect(target / _DATABASE)) as copy:
                source.backup(copy, pages=-1, progress=_busy)
    os.chmod(target / _DATABASE, 0o644)
    _flush(target / _DATABASE)
    _put(target / _LATEST, (BASE / _LATEST).read_bytes(), 0o600)
    _require(before == _stamp(BASE, live=live), "billing ledger changed during backup")
    return before


def pack():
    _private(BASE)
    with tempfile.TemporaryDirectory(dir=BASE, prefix=".ledger-") as tmp:
        root = Path(tmp)
        before = _backup(root)
        state, latest, rows = _inspect(root)
        _require(json.loads(latest) == state, "latest.json disagrees with billing state")
        encoded, checksum = _compress(root / _DATABASE)
        payload = dict(
            protocol=1,
            billing_ts=state["ts"],
            billing_rows=rows,
            billing_db=encoded,
            billing_latest=base64.b64encode(latest).decode("ascii"),
            billing_sha256=checksum,
            billing_latest_sha256=_digest(latest),
        )
        _require(before == _stamp(BASE, live=True), "billing source moved")
        return payload


def _stage(payload, root):
    _require(isinstance(payload, dict) and payload.get("protocol") == 1, "unsupported ledger transfer")
    data = payload.get("billing_db")
    meta = payload.get("billing_latest")
    _require(
        isinstance(data, str)
        and isinstance(meta, str)
        and len(meta) <= _JSON_LIMIT * 2,
        "bad ledger sizes",
    )
    checksum = _expand(data, root / _DATABASE)
    latest = base64.b64decode(meta, validate=True)
    _require(
        len(latest) <= _JSON_LIMIT
        and checksum == payload.get("billing_sha256")
        and _digest(latest) == payload.get("billing_latest_sha256"),
        "billing checksum mismatch",
    )
    _put(root / _LATEST, latest, 0o600)
    state, raw, rows = _inspect(root)
    _require(
        json.loads(raw) == state
        and state["ts"] == payload.get("billing_ts")
        and rows == payload.get("billing_rows"),
        "invalid ledger state or receipt",
    )
    return {
        key: payload[key]
        for key in ("billing_sha256", "billing_latest_sha256", "billing_ts", "billing_rows")
    }


def _preserves(older, incoming, stamp):
    # Older standby samples may be unrelated, but previously billed spans
    # and their native rates must not silently disappear from the retained interval.
    with closing(_db(older)) as db:
        db.execute("ATTACH DATABASE ? AS newer", ((incoming / _DATABASE).as_uri() + "?mode=ro",))
        for name in ("spans", "native_rates"):
            lost = db.execute(
                f"SELECT * FROM main.{name} WHERE t>=? EXCEPT SELECT * FROM newer.{name} LIMIT 1",
                (stamp - _RETENTION,),
            ).fetchone()
            _require(lost is None, "divergent billing spans; reconcile before failover")


def _receipt(root, receipt):
    state, latest, rows = _inspect(root)
    _require(
        state == json.loads(latest)
        and rows == receipt["billing_rows"]
        and state["ts"] == receipt["billing_ts"]
        and _digest(latest) == receipt["billing_latest_sha256"]
        and _file_digest(root / _DATABASE) == receipt["billing_sha256"],
        "billing publication readback failed",
    )


def _quiesce_receiver():
    # The caller has fenced all billing writers. BEGIN EXCLUSIVE in WAL mode
    # would still admit readers, and replacing its inode could orphan a WAL.
    # Have SQLite checkpoint and switch the receiver itself before taking the
    # final rollback copy. An open WAL reader/writer prevents this transition.
    # The next normal billing tick re-enables WAL on the published database.
    _stamp(BASE, live=True)
    path = BASE / _DATABASE
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0.3)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        _require(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                 "cannot quiesce WAL")
    _stamp(BASE)


def install(payload):
    _private(BASE)
    with (
        tempfile.TemporaryDirectory(dir=BASE, prefix=".incoming-") as new,
        tempfile.TemporaryDirectory(dir=BASE, prefix=".old-") as old,
    ):
        incoming, prior = Path(new), Path(old)
        receipt = _stage(payload, incoming)
        ts = receipt["billing_ts"]
        backup = BASE / (".handoff-prev-" + receipt["billing_sha256"])
        if _inspect(BASE)[0]["ts"] > ts:
            raise ValueError("refusing older billing snapshot")
        _quiesce_receiver()
        before = _backup(prior, live=False)
        state, latest, _ = _inspect(prior)
        old_latest = json.loads(latest)
        _require(
            type(old_latest.get("ts")) is int and max(state["ts"], old_latest["ts"]) <= ts,
            "refusing older billing snapshot",
        )
        old_db_hash = _file_digest(prior / _DATABASE)
        old_latest_hash = _digest(latest)
        identical = old_db_hash == receipt["billing_sha256"]
        if identical and old_latest_hash == receipt["billing_latest_sha256"]:
            _require(before == _stamp(BASE), "ledger changed during verification")
            _flush(BASE)
            return dict(
                receipt, ok=True, changed=False, backup=backup.name if backup.is_dir() else None
            )
        if not identical:
            _require(state["ts"] < ts and state == old_latest, "local ledger not strictly older")
            _preserves(prior, incoming, ts)
        if os.path.lexists(backup):
            _private(backup)
            saved = json.loads((backup / "receipt.json").read_bytes())
            _require(
                saved["incoming"] == receipt
                and old_latest_hash == saved["latest"]
                and (identical or old_db_hash == saved["database"]),
                "unrelated pending billing backup",
            )
            _stamp(backup)
            _require(
                _file_digest(backup / _DATABASE) == saved["database"]
                and _digest((backup / _LATEST).read_bytes()) == saved["latest"],
                "damaged previous ledger",
            )
        else:
            _require(not identical, "incomplete ledger without a matching recovery record")
            saved = dict(database=old_db_hash, latest=old_latest_hash, incoming=receipt)
            _put(prior / "receipt.json", json.dumps(saved, sort_keys=True).encode(), 0o600)
            _flush(prior)
            os.rename(prior, backup)
            _flush(BASE)

        # The caller keeps writers fenced. Re-check the real inode after
        # taking SQLite's exclusive lock so a late commit cannot be overwritten.
        # Never open/close another fd on the locked inode until publication.
        _require(before == _stamp(BASE), "concurrent ledger write")
        with closing(_db(BASE, writable=True)) as locked:
            _require(before == _stamp(BASE), "concurrent ledger write")
            if not identical:
                os.replace(incoming / _DATABASE, BASE / _DATABASE)
                _flush(BASE)
            os.replace(incoming / _LATEST, BASE / _LATEST)
            _flush(BASE)
            locked.rollback()
        _receipt(BASE, receipt)
        return dict(receipt, ok=True, changed=True, backup=backup.name)
