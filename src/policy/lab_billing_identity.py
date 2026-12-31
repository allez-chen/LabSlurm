"""Billing identities only. Never authorize access or job control from a billing alias."""

import json, re
from pathlib import Path

_PATH = Path('/etc/slurm/billing_aliases.json')


def _read():
    data = json.loads(_PATH.read_text())['billing_aliases']
    if (any(not re.fullmatch('[a-z0-9][a-z0-9._-]*', x) for x in [*data, *data.values()])
            or set(data) & set(data.values())):
        raise ValueError('Invalid or chained billing alias')
    return data


def _stamp():
    try:
        st = _PATH.stat()
        return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size
    except FileNotFoundError:
        return None


import threading
import time
_lock = threading.Lock()
_stamp_at_load = _stamp()
ALIASES = _read()
_next = 0


def _aliases():
    global _next, ALIASES, _stamp_at_load
    now = time.monotonic()
    if now >= _next:
        with _lock:
            if now >= _next:
                stamp = _stamp()
                if stamp != _stamp_at_load:
                    ALIASES = _read()
                    _stamp_at_load = stamp
                _next = now + 1
    return ALIASES


def owner(name):
    return _aliases().get(name.lower(), name.lower())


def canonical(acct):
    return 'u_' + owner(acct[2:]) if acct.startswith('u_') else acct


def accounts(acct):
    names = _aliases()
    root = 'u_' + names.get(acct[2:].lower(), acct[2:].lower()) if acct.startswith('u_') else acct
    return (root,) + tuple('u_' + k for k, v in names.items() if 'u_' + v == root)


def dispatch_owner(line):
    # Final broker-supplied flag only. Ignore earlier tokens inside job names.
    m = re.search(
        r'(?:^|\s)--comment=LAB_OWNER=([a-zA-Z0-9._-]+);(?:LAB_TARGET=[a-zA-Z0-9._-]+;|LEGACY_HOLD=1;)'
        r'(?:LAB_MODE=(?:pin|auto);)?(?:LAB_CPU_ONLY=1;LAB_MPS=0;LAB_AUTO=1;LAB_KEY=[0-9a-f]{32};|'
        r'(?:LAB_MPS=[01];)?(?:LAB_VRAM=[0-9]{1,3};(?:LAB_GPUS=[1-9][0-9]?;)?'
        r'(?:LAB_TIER=[012];|(?=LAB_AUTO=1;LAB_KEY=[0-9a-f]{32};)))?(?:LAB_AUTO=[01];LAB_KEY=[0-9a-f]{32};)?)'
        r'(?:LAB_RAM=E[12];)?$',
        line.strip(),
    )
    return m[1] if m else None
