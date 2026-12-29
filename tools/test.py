"""Run a rendered checkout with local fixtures. No credentials or active cluster required."""
import argparse
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile

from lab import render, ROOT


def prepare(path):
    bundle = path / 'render'
    render(bundle)
    src = path / 'source'
    src.mkdir()
    host = bundle / 'head'
    for part in (
        'opt/lab-slurm/web', 'opt/lab-slurm/wrappers', 'opt/lab-slurm/bin',
        'usr/libexec', 'opt/lab-slurm/docs', 'etc/slurm', 'opt/lab-slurm', 'home',
    ):
        for file in (host / part).iterdir():
            if file.is_file() and not (src / file.name).exists():
                shutil.copyfile(file, src / file.name)
    # Keep the production loader fail-closed. Only redirect its path in this disposable copy.
    aliases = path / 'billing_aliases.json'
    aliases.write_text('{"billing_aliases":{}}')
    identity = src / 'lab_billing_identity.py'
    old = "'/etc/slurm/billing_aliases.json'"
    code = identity.read_text()
    if code.count(old) != 1:
        raise RuntimeError('update test alias fixture for changed identity loader')
    identity.write_text(code.replace(old, repr(str(aliases))))
    names = []
    for test in sorted((ROOT / 'tests').glob('test_*.py')):
        shutil.copyfile(test, path / test.name)
        names.append(test.stem)
    for part in ('tools', 'config', 'src', 'docs', 'slurm', 'variants', 'systemd'):
        shutil.copytree(ROOT / part, path / part, ignore=shutil.ignore_patterns('__pycache__'))
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--isolated', action='store_true', help='new interpreter per test module')
    parser.add_argument('--shuffle', type=int, metavar='SEED', help='shuffle module import order')
    parser.add_argument('modules', nargs='*', help='optional module names, e.g. test_update')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as sandbox:
        path = Path(sandbox)
        names = prepare(path)
        if args.modules:
            if set(args.modules) - set(names):
                parser.error('unknown module')
            names = args.modules
        if args.shuffle is not None:
            random.Random(args.shuffle).shuffle(names)
        # Add the log hooks after interpreter startup. Never import their sitecustomize here.
        bootstrap = (
            "import sys, unittest; "
            "sys.path[:0] = ['source','tools','render/head/usr/libexec/lab-fast-logs']; "
            "unittest.main(module=None)"
        )
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(path), 'LANG': 'C.UTF-8',
               'PYTHONDONTWRITEBYTECODE': '1'}
        failed = []
        for group in ([[n] for n in names] if args.isolated else [names]):
            if args.isolated:
                print('Module', group[0], flush=True)
            rc = subprocess.call([sys.executable, '-B', '-c', bootstrap, *group], cwd=path, env=env)
            if rc:
                failed.append(group[0] if args.isolated else 'suite')
        if failed:
            print('Failed:', ', '.join(failed), file=sys.stderr)
        return int(bool(failed))


if __name__ == '__main__':
    sys.exit(main())
