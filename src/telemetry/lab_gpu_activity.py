"""Read-only NVML process samples. Never infer an idle PID from a missing device sample."""

import ctypes as C
import json, os, time, tempfile
from pathlib import Path

BASE = Path('/run/lab-gpu-activity')


class Sample(C.Structure):
    _fields_ = [
        (x, C.c_ulonglong if x == 'ts' else C.c_uint) for x in 'pid ts sm mem enc dec'.split()
    ]


def devices():
    lib = C.CDLL('libnvidia-ml.so.1')

    def check(code):
        if code:
            raise RuntimeError('NVML ' + str(code))

    check(lib.nvmlInit_v2())
    count = C.c_uint()
    check(lib.nvmlDeviceGetCount_v2(C.byref(count)))
    out = {}
    for idx in range(count.value):
        h = C.c_void_p()
        check(lib.nvmlDeviceGetHandleByIndex_v2(idx, C.byref(h)))
        uuid = C.create_string_buffer(96)
        check(lib.nvmlDeviceGetUUID(h, uuid, len(uuid)))
        out[uuid.value.decode()] = h
    return lib, out


NVML_SUCCESS = 0
NVML_ERROR_NOT_FOUND = 6


def update(old, rows, now, result=NVML_SUCCESS):
    """Keep the collector heartbeat independent of non-zero utilization samples."""
    seen = {k: v for k, v in old.get('seen', {}).items() if -1 <= now - v < 360}
    invalid = dict(poll=now, ok=False, seen=seen)
    if result not in (NVML_SUCCESS, NVML_ERROR_NOT_FOUND):
        return invalid
    if result == NVML_ERROR_NOT_FOUND and rows:
        return invalid
    active = {}
    for x in rows:
        if (
            x.pid <= 0
            or not 0 < x.ts <= 1e6 * (now + 1)
            or not all(0 <= v <= 100 for v in (x.sm, x.mem, x.enc, x.dec))
        ):
            return invalid
        if x.sm or x.mem or x.enc or x.dec:
            pid = str(x.pid)
            active[pid] = max(active.get(pid, 0), x.ts / 1e6)
    for pid, ts in active.items():
        if now - ts < 360:
            seen[pid] = max(ts, seen.get(pid, 0))
    if not active:
        # A successful empty query alone never grants a new idle exception.
        return dict(poll=now, ok=True, empty=True, seen=seen)
    stamp = max(active.values())
    if now - stamp > 3:
        return invalid
    continuous = (
        old.get('ok')
        and 0 <= now - old.get('poll', 0) < 2
        and 0 <= stamp - old.get('stamp', 0) <= 3
    )
    since = old.get('since', stamp) if continuous else stamp
    return dict(since=since, stamp=stamp, poll=now, ok=True, empty=False, seen=seen)


def main():
    lib, handles = devices()
    windows = {}
    cursors = {}
    buf = (Sample * 2048)()
    while True:
        for uuid, h in handles.items():
            cursor = cursors.get(uuid, 0)
            if cursor > int(time.time()*1e6):
                cursor = 0
            n = C.c_uint(len(buf))
            ret = lib.nvmlDeviceGetProcessUtilization(h, buf, C.byref(n), C.c_ulonglong(cursor))
            if ret == 7 and len(buf) < n.value <= 32768:
                buf = (Sample * n.value)()
                ret = lib.nvmlDeviceGetProcessUtilization(h, buf, C.byref(n), C.c_ulonglong(cursor))
            rows = buf[:n.value] if ret == 0 else []
            now = time.time()
            old = windows.get(uuid, {})
            cur = update(old, rows, now, ret)
            if rows and all(0 < r.ts <= (now+1)*1e6 for r in rows):
                cursors[uuid] = max(cursor, max(r.ts for r in rows))
            if (cur.get('empty') and old.get('ok') and not old.get('empty')
                    and 0 <= now-old.get('stamp', 0) <= 3 and 0 <= now-old['poll'] < 2):
                cur = dict(old, poll=now, seen=cur['seen'])
            windows[uuid] = cur
        with tempfile.NamedTemporaryFile(mode='w', dir=BASE, delete=False) as f:
            json.dump(windows, f, separators=(',', ':'))
        os.replace(f.name, BASE / 'window')
        time.sleep(0.5)


if __name__ == '__main__':
    main()
