"""One second samples. Only job IDs and per-device aggregates leave this process."""
import ctypes as C
import json
import os
import re
import stat
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

POINTS = Path('/run/lab-vram/points')
MIB = 1024**2


class Process(C.Structure):
    _fields_ = [('pid', C.c_uint), ('used', C.c_ulonglong),
                ('gpuInstance', C.c_uint), ('computeInstance', C.c_uint)]


class Memory(C.Structure):
    _fields_ = [(k, C.c_ulonglong) for k in ('total', 'free', 'used')]


def job(pid):
    try:
        m = re.search(r'/job_([1-9][0-9]{0,9})(?:/|$)', Path(f'/proc/{pid}/cgroup').read_text())
        return m[1] if m else None
    except OSError:
        return None


def aggregate(rows, lookup=job):
    by_pid = {}
    unavailable = False
    for pid, used in rows:
        if used == 2**64-1 and pid > 0:
            unavailable = True
            continue
        if pid <= 0 or used < 0 or used >= 2**50:
            raise ValueError('invalid NVML sample')
        by_pid[pid] = max(by_pid.get(pid, 0), used)
    if unavailable and not by_pid:
        raise ValueError('no usable NVML samples')
    out = {}
    for pid, used in by_pid.items():
        j = lookup(pid)
        if j and used:
            item = out.setdefault(j, [0, 0])
            item[0] += used
            item[1] += 1
    for item in out.values():
        item[0] = (item[0] + MIB - 1) // MIB
    return out


def sample(lib, handle, buf):
    rows = []
    for kind in ('Compute', 'MPSCompute', 'Graphics'):
        method = getattr(lib, 'nvmlDeviceGet' + kind + 'RunningProcesses_v3', None)
        if not method:
            return None
        count = C.c_uint(len(buf))
        if method(handle, C.byref(count), buf) or count.value > len(buf):
            return None
        rows.extend((x.pid, x.used) for x in buf[:count.value])
    mem = Memory()
    if lib.nvmlDeviceGetMemoryInfo(handle, C.byref(mem)) or not 0 < mem.used <= mem.total:
        return None
    return [mem.total // MIB, (mem.used + MIB - 1) // MIB, aggregate(rows)]


def recent():
    # The collector runs as root. Never follow links into a submitter's files.
    try:
        fd = os.open(POINTS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 131072:
                return []
            rows = json.loads(f.read(131073))
        return rows[-60:] if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from lab_gpu_activity import devices
    lib, handles = devices()
    buf = (Process * 1024)()
    frames = deque(maxlen=60)
    while True:
        now = time.time()
        cards = {}
        for uuid, h in handles.items():
            try:
                point = sample(lib, h, buf)
                if point:
                    cards[uuid] = point
            except ValueError:
                continue
        frames.append([int(now), cards])
        with tempfile.NamedTemporaryFile(mode='w', dir=POINTS.parent, delete=False) as f:
            json.dump(list(frames), f, separators=(',', ':'))
        os.replace(f.name, POINTS)
        time.sleep(max(.1, now + 1 - time.time()))


if __name__ == '__main__':
    main()
