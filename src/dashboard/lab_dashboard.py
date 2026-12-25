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
    """Single-flight refresh. Only concurrent display readers may use a recent copy."""
    def __init__(self, ttl=1.0):
        from threading import Condition
        self._ttl = ttl
        self._lock = Condition()
        self._value = None
        self._deadline = 0
        self._loading = False
        self._generation = 0

    def invalidate(self):
        with self._lock:
            self._generation += 1
            self._value = None
            self._deadline = 0

    def read(self, loader):
        with self._lock:
            while True:
                now = monotonic()
                if self._value is not None and (now < self._deadline or
                        (self._loading and now < self._deadline + 2)):
                    value = self._value
                    break
                if not self._loading:
                    self._loading = True
                    generation = self._generation
                    value = None
                    break
                self._lock.wait()
        if value is not None:
            return _clone(value)
        try:
            value = loader()
            with self._lock:
                if generation == self._generation:
                    if not value.get("queue_error") and value.get("slurm_nodes"):
                        self._value = value
                        self._deadline = monotonic() + self._ttl
                    else:
                        self._value = None
            return _clone(value)
        finally:
            with self._lock:
                self._loading = False
                self._lock.notify_all()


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
        return '<section class="panel">使用说明暂时不可用，请稍后重试。</section>'


def sections(markdown, shards):
    blocks = []
    opened = False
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
            if opened:
                blocks.append("</section>")
            opened = True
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
    return "".join(blocks) + ("</section>" if opened else "")
