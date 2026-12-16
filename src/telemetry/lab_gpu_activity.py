"""Read-only NVML process samples. Never infer an idle PID from a missing device sample."""

import ctypes as C
import json, os, time, tempfile
from pathlib import Path

BASE = Path('/run/lab-gpu-activity')


class Sample(C.Structure):
    _fields_ = [(x, C.c_ulonglong if x == 'ts' else C.c_uint) for x in 'pid ts sm mem enc dec'.split()]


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


def update(old, rows, now):
    # NVML reports non-zero activity only. Require advancing, fresh GPU-local PID data.
    if not rows or any(
        x.pid <= 0
        or not 0 < x.ts <= 1e6 * (now + 1)
        or any(v > 100 for v in (x.sm, x.mem, x.enc, x.dec))
        for x in rows
    ):
        return {}
    active = {str(x.pid): x.ts / 1e6 for x in rows if x.sm or x.mem or x.enc or x.dec}
    if not active:
        return {}
    stamp = max(active.values())
    if now - stamp > 3:
        return {}
    if not 0 <= now - old.get('poll', 0) < 2 or not 0 <= stamp - old.get('stamp', 0) <= 3:
        old = {}
    seen = {k: v for k, v in old.get('seen', {}).items() if now - v < 360}
    for pid, ts in active.items():
        seen[pid] = max(ts, seen.get(pid, 0))
    return dict(since=old.get('since', stamp), stamp=stamp, poll=now, seen=seen)


def main():
    lib, handles = devices()
    windows = {}
    buf = (Sample * 2048)()
    while True:
        for uuid, h in handles.items():
            n = C.c_uint(len(buf))
            ret = lib.nvmlDeviceGetProcessUtilization(h, buf, C.byref(n), C.c_ulonglong(0))
            windows[uuid] = update(
                windows.get(uuid, {}), buf[: n.value] if ret == 0 else [], time.time()
            )
        with tempfile.NamedTemporaryFile(mode='w', dir=BASE, delete=False) as f:
            json.dump(windows, f, separators=(',', ':'))
        os.replace(f.name, BASE / 'window')
        time.sleep(0.5)


if __name__ == '__main__':
    main()
