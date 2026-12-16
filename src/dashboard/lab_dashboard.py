"""Public telemetry only. Session state, actions and placement are always live."""

from copy import deepcopy
import html
import re
from pathlib import Path
from threading import Lock
from time import monotonic

VERSION_FILE = Path('/etc/slurm/lab-release-version')


def installed_version():
    """Read per request so a release or rollback needs no dashboard restart."""
    try:
        value = VERSION_FILE.read_text(encoding='ascii').strip()
    except (OSError, UnicodeError):
        return 'dev'
    return value if re.fullmatch(r'V[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}', value) else 'dev'


class StatusSnapshot:
    def __init__(self, ttl=1.0):
        self._ttl = ttl
        self._lock = Lock()
        self._value = None
        self._deadline = 0

    def read(self, loader):
        with self._lock:
            if self._value is None or monotonic() >= self._deadline:
                self._value = None
                value = loader()
                if not value.get("queue_error") and value.get("slurm_nodes"):
                    self._value = value
                    self._deadline = monotonic() + self._ttl
            else:
                value = self._value
        # API redaction and personal filters must never mutate another view.
        return deepcopy(value)


def documentation(shards):
    """Render a deliberately small Markdown subset, with no raw HTML."""
    path = Path("/opt/lab-slurm/docs/README_SLURM.md")
    return sections(path.read_text(encoding="utf-8"), shards)


def sections(markdown, shards):
    blocks = []
    code = None
    for raw in markdown.splitlines():
        if raw.startswith("```"):
            if code is None:
                code = []
            else:
                blocks.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
                code = None
        elif code is not None:
            code.append(raw)
        elif raw.startswith("## "):
            if blocks:
                blocks.append("</section>")
            blocks.append(
                '<section class="panel"><h2 class="panel-title">' + html.escape(raw[3:]) + "</h2>"
            )
        elif raw.startswith("### "):
            blocks.append("<h3>" + html.escape(raw[4:]) + "</h3>")
        elif raw and not raw.startswith("#"):
            text = "".join(
                "<code>" + html.escape(part) + "</code>" if i % 2 else html.escape(part)
                for i, part in enumerate(raw.split("`"))
            )
            blocks.append("<p>" + text + "</p>")
            if raw.startswith("单卡分片"):
                blocks.append(
                    '<div class="machines">'
                    + ''.join(
                        '<div><code>'
                        + html.escape(node)
                        + '</code><strong>'
                        + str(int(count))
                        + ' 片</strong></div>'
                        for node, count in shards.items()
                    )
                    + '</div>'
                )
    return "".join(blocks) + "</section>"
