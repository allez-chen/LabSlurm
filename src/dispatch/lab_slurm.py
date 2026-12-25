"""Best-effort LabSlurm counters for a single training loop. Standard library only."""

import os
import re
import socket
import threading
import time

__all__ = ['progress']

_SOCKET = '/run/lab-progress.sock'
_INTERVAL = 45.0
_lock = threading.Lock()
_next = 0.0
_final = None


def _child():
    global _lock, _next, _final
    _lock = threading.Lock()
    _next, _final = 0.0, None


os.register_at_fork(after_in_child=_child)


def _send(payload):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
            conn.settimeout(0.3)
            conn.connect(_SOCKET)
            conn.sendall(payload)
            conn.recv(1)
    except OSError:
        pass  # The next reporting interval is the next opportunity. Never queue retries.


def progress(current: int, total: int) -> bool:
    """Queue completed/total work at most every 45 s. True means queued, not delivered.

    Call from the main training loop on rank zero using Python integers.
    No CUDA synchronization, subprocess, or log reader is involved.
    """
    global _next, _final
    if (
        type(current) is not int
        or type(total) is not int
        or not 0 <= current <= total <= 10**15
        or total == 0
    ):
        return False
    now = time.monotonic()
    if (now < _next and current != total) or not _lock.acquire(blocking=False):
        return False
    try:
        if now < _next and (current != total or _final == total):
            return False
        job = os.getenv('SLURM_JOB_ID', '')
        if not re.fullmatch('[1-9][0-9]{0,8}', job):
            return False
        if any(
            os.getenv(key, '0') != '0'
            for key in ('RANK', 'SLURM_PROCID', 'OMPI_COMM_WORLD_RANK')
        ):
            return False
        _final = total if current == total else None
        _next = now + _INTERVAL
        payload = f'{job} {current} {total}'.encode('ascii')
        threading.Thread(
            target=_send, args=(payload,), daemon=True, name='lab-progress'
        ).start()
        return True
    except (OSError, RuntimeError):
        return False
    finally:
        _lock.release()
