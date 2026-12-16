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
_LIMIT = 128 * 1024**2
_JSON_LIMIT = 4 * 1024**2
_RETENTION = 30 * 86400


def _require(condition, why):
    if not condition:
        raise ValueError(why)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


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


def _stamp(root):
    _private(root)
    for suffix in ("-wal", "-shm", "-journal"):
        _require(not os.path.lexists(root / (_DATABASE + suffix)), "busy SQLite sidecar")
    out = []
    for key, limit in ((_DATABASE, _LIMIT), (_LATEST, _JSON_LIMIT)):
        info = (root / key).lstat()
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o022
            and 0 < info.st_size <= limit,
            "unsafe ledger file",
        )
        out.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return out


def _db(root, writable=False):
    path = root / _DATABASE
    # Refuse WAL-format files even when the sidecars are currently absent.
    with path.open("rb") as stream:
        head = stream.read(20)
    _require(
        head[:16] == b"SQLite format 3\0" and head[18:20] == b"\x01\x01", "unsupported SQLite journal"
    )
    mode = "rw" if writable else "ro"
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0.3)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        if writable:
            db.execute("BEGIN EXCLUSIVE")
        else:
            db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise


def _inspect(root):
    _stamp(root)
    with closing(_db(root)) as db:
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
    return state, latest, rows


def _busy(code, remaining, total):
    # Connection.backup retries SQLITE_BUSY and SQLITE_LOCKED indefinitely
    # unless a progress callback cancels the operation.
    if code in (5, 6):
        raise RuntimeError("billing database is busy")


def _backup(target):
    before = _stamp(BASE)
    with closing(_db(BASE)) as source, closing(sqlite3.connect(target / _DATABASE)) as copy:
        source.backup(copy, pages=-1, progress=_busy)
    os.chmod(target / _DATABASE, 0o644)
    _flush(target / _DATABASE)
    _put(target / _LATEST, (BASE / _LATEST).read_bytes(), 0o600)
    _require(before == _stamp(BASE), "billing ledger changed during backup")
    return before


def pack():
    _private(BASE)
    with tempfile.TemporaryDirectory(dir=BASE, prefix=".ledger-") as tmp:
        root = Path(tmp)
        before = _backup(root)
        state, latest, rows = _inspect(root)
        _require(json.loads(latest) == state, "latest.json disagrees with billing state")
        db = (root / _DATABASE).read_bytes()
        payload = dict(
            protocol=1,
            billing_ts=state["ts"],
            billing_rows=rows,
            billing_db=base64.b64encode(zlib.compress(db, 3)).decode("ascii"),
            billing_latest=base64.b64encode(latest).decode("ascii"),
            billing_sha256=_digest(db),
            billing_latest_sha256=_digest(latest),
        )
        _require(before == _stamp(BASE), "billing source moved")
        return payload


def _stage(payload, root):
    _require(isinstance(payload, dict) and payload.get("protocol") == 1, "unsupported ledger transfer")
    data = payload.get("billing_db")
    meta = payload.get("billing_latest")
    _require(
        isinstance(data, str)
        and len(data) <= _LIMIT * 2
        and isinstance(meta, str)
        and len(meta) <= _JSON_LIMIT * 2,
        "bad ledger sizes",
    )
    stream = zlib.decompressobj()
    db = stream.decompress(base64.b64decode(data, validate=True), _LIMIT + 1)
    _require(
        len(db) <= _LIMIT and stream.eof and not stream.unused_data and not stream.unconsumed_tail,
        "invalid compressed ledger",
    )
    latest = base64.b64decode(meta, validate=True)
    _require(
        len(latest) <= _JSON_LIMIT
        and _digest(db) == payload.get("billing_sha256")
        and _digest(latest) == payload.get("billing_latest_sha256"),
        "billing checksum mismatch",
    )
    _put(root / _DATABASE, db, 0o644)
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
        and _digest((root / _DATABASE).read_bytes()) == receipt["billing_sha256"],
        "billing publication readback failed",
    )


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
        before = _backup(prior)
        state, latest, _ = _inspect(prior)
        old_latest = json.loads(latest)
        _require(
            type(old_latest.get("ts")) is int and max(state["ts"], old_latest["ts"]) <= ts,
            "refusing older billing snapshot",
        )
        old_db_hash = _digest((prior / _DATABASE).read_bytes())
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
                _digest((backup / _DATABASE).read_bytes()) == saved["database"]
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
