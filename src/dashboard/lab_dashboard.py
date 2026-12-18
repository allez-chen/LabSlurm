"""Public telemetry only. Session state, actions and placement are always live."""

import html
import re
from pathlib import Path
from threading import Lock
from time import monotonic

VERSION_FILE = Path('/etc/slurm/lab-release-version')
_README_PATH = Path('/opt/lab-slurm/docs/README_SLURM.md')
_RE_VERSION = re.compile(r'V[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}')

_version_lock = Lock()
_version_cache = (None, 'dev')
_doc_lock = Lock()
_doc_cache = (None, None, '')


def _clone(value):
    """Fast recursive cloner for JSON-compatible dict/list trees (avoids copy.deepcopy memo overhead)."""
    t = type(value)
    if t is dict:
        return {k: _clone(v) for k, v in value.items()}
    if t is list:
        return [_clone(x) for x in value]
    if t is tuple:
        return tuple(_clone(x) for x in value)
    return value


def _stat_sig(path):
    st = path.stat()
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def installed_version():
    """Read per request via stat signature so a release or rollback needs no dashboard restart."""
    global _version_cache
    try:
        sig = _stat_sig(VERSION_FILE)
        with _version_lock:
            if _version_cache[0] == sig:
                return _version_cache[1]
        raw = VERSION_FILE.read_text(encoding='ascii').strip()
        val = raw if _RE_VERSION.fullmatch(raw) else 'dev'
        with _version_lock:
            _version_cache = (sig, val)
        return val
    except (OSError, UnicodeError):
        return 'dev'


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
        return _clone(value)


def documentation(shards):
    """Render a deliberately small Markdown subset, with no raw HTML, cached by mtime."""
    global _doc_cache
    shards_key = tuple(shards.items())
    try:
        sig = _stat_sig(_README_PATH)
        with _doc_lock:
            if _doc_cache[0] == sig and _doc_cache[1] == shards_key:
                return _doc_cache[2]
        rendered = sections(_README_PATH.read_text(encoding="utf-8"), shards)
        with _doc_lock:
            _doc_cache = (sig, shards_key, rendered)
        return rendered
    except OSError:
        return sections(_README_PATH.read_text(encoding="utf-8"), shards)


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
