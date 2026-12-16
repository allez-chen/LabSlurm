"""Optional private labels issued by the operator, never distributed with the code."""

import json
from pathlib import Path


def _read():
    try:
        rows = json.loads(Path('/etc/slurm/lab-reviewed-failures.json').read_text())
        return {
            (str(j), str(node), int(begin), int(end)): str(reason)
            for j, node, begin, end, reason in rows
        }
    except (OSError, ValueError, TypeError, OverflowError):
        return {}


HISTORY = _read()
