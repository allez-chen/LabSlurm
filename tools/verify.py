"""Offline source and layout consistency gate. Never executes a rendered program."""

import argparse
import ast
import collections
import json
import re
import subprocess
import tempfile
from pathlib import Path

from lab import render, require
from package import approved

# These imports occur inside role-gated functions. Other routes must be self-contained.
ROLE_ONLY = {
    ("lab_job_events.py", "lab_recent_cache"): {"head", "standby"},
    ('lab_job_events.py', 'lab_retry_view'): {'head', 'standby'},
    ('lab_notice_disk.py', 'lab_notice_settings'): {'head', 'standby'},
    ('lab_ram.py', 'lab_queue_wait'): {'head', 'standby'},
    ('lab-node-userctl', 'lab_pool_worker'): {'head', 'standby', 'worker'},
    ('lab-node-userctl', 'lab_storage_acl'): {'head', 'standby', 'worker'},
}

_RE_SERVICE_DEP = re.compile(
    r'(?:^|\s|=)[+!-]?(/(?:opt/lab-slurm/|usr/libexec/lab[-_]|usr/local/lib(?:exec)?/lab-)[a-zA-Z0-9/_.-]+)',
    re.M,
)


def imports(text):
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            yield from (entry.name.split('.')[0] for entry in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module.split('.')[0]


def validate(site, lint=False):
    files = approved()
    managed = {row['source'] for row in json.loads(files['config/layout.json']) if 'source' in row}
    for path in files:
        if path.startswith(('src/', 'variants/', 'systemd/', 'config/files/')) and not path.startswith(
            'src/native/'
        ):
            require(path in managed, 'Unmapped component ' + path)
    counts = collections.Counter()
    seen = set()
    parsed_imports = {}
    if lint:
        from pyflakes.api import check
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / 'tree'
        entries = render(base, site)
        for node, table in entries.items():
            available = {Path(name).stem for name in table}
            for target, row in table.items():
                if 'link' in row:
                    destination = row['link']
                    require(
                        destination in table
                        or destination == '/dev/null'
                        or destination.startswith('/shared/tools/'),
                        'Unresolved link ' + target,
                    )
                if 'source' not in row:
                    continue
                path = base / node / target[1:]
                raw = path.read_text()
                kind = 'text'
                first_line = raw.splitlines()[0] if raw else ''
                if path.suffix == '.py' or (first_line.startswith('#!') and 'python' in first_line):
                    kind = 'python'
                    libs = parsed_imports.get(raw)
                    if libs is None:
                        libs = tuple(dict.fromkeys(lib for lib in imports(raw) if lib.startswith('lab_')))
                        parsed_imports[raw] = libs
                    for lib in libs:
                        if lib in available:
                            continue
                        require(
                            node not in ROLE_ONLY.get((path.name, lib), set(entries)),
                            'Missing module in ' + node + ': ' + lib,
                        )
                elif first_line.startswith('#!') and 'sh' in first_line:
                    kind = 'shell'
                elif path.suffix in ('.service', '.timer', '.socket'):
                    kind = 'unit'
                    for dep in _RE_SERVICE_DEP.findall(raw):
                        if '/25.11.9/' not in dep and not dep.endswith(('/bin', '/sbin')):
                            require(dep in table, 'Unknown service dependency ' + dep + ' for ' + node)
                if raw in seen:
                    continue
                seen.add(raw)
                counts[kind] += 1
                if lint and kind == 'python':
                    require(not check(raw, row['source']), 'Lint error: ' + row['source'])
        if lint:
            subprocess.run(
                [
                    'cppcheck',
                    '--quiet',
                    '--enable=warning,portability,performance',
                    '--error-exitcode=2',
                    '--suppress=missingIncludeSystem',
                    '-D__x86_64__',
                    '-DSLURM_VERSION_NUMBER=0x190b09',
                    str(base / 'build-input/src/native'),
                ],
                check=True,
            )
    print(
        'Approved files',
        len(files),
        'roles',
        len(entries),
        'mappings',
        sum(map(len, entries.values())),
        'unique rendered files',
        dict(counts),
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path)
    parser.add_argument(
        '--lint', action='store_true', help='Require Pyflakes and Cppcheck for the rendered sources'
    )
    opts = parser.parse_args()
    validate(opts.site, opts.lint)
