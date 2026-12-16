"""Run the offline regression suite in an isolated render. No access to a real cluster is needed."""

import sys, tempfile, shutil, subprocess
from pathlib import Path
from lab import render, ROOT

with tempfile.TemporaryDirectory() as sandbox:
    path = Path(sandbox)
    bundle = path / 'render'
    render(bundle)
    src = path / 'source'
    src.mkdir()
    host = bundle / 'head'
    for part in (
        'opt/lab-slurm/web',
        'opt/lab-slurm/wrappers',
        'opt/lab-slurm/bin',
        'usr/libexec',
        'opt/lab-slurm/docs',
        'etc/slurm',
        'opt/lab-slurm',
        'home',
    ):
        for file in (host / part).iterdir():
            if file.is_file() and not (src / file.name).exists():
                shutil.copyfile(file, src / file.name)
    for test in sorted((ROOT / 'tests').glob('test_*.py')):
        shutil.copyfile(test, path / test.name)
    shutil.copytree(ROOT / 'tools', path / 'tools', ignore=shutil.ignore_patterns('__pycache__'))
    for part in ['config', 'src', 'docs', 'slurm', 'variants', 'systemd']:
        shutil.copytree(ROOT / part, path / part)
    env = {
        'PATH': '/usr/bin:/bin',
        'HOME': str(path),
        'LANG': 'C.UTF-8',
        'PYTHONDONTWRITEBYTECODE': '1',
    }
    sys.exit(
        subprocess.call(
            [sys.executable, '-B', '-m', 'unittest', 'discover', '-s', str(path)], cwd=path, env=env
        )
    )
