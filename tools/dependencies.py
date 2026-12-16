"""Local check for external tools. Does not launch Slurm, contact a server or read key material."""

import argparse, importlib.util, shutil, sys, ctypes.util
from pathlib import Path
from lab import ARCHIVE, SHA256, digest


def check(section, path=None):
    entries = {}
    names = {
        'build': 'make patch gcc g++ ar ranlib nm readelf',
        'runtime': 'ssh ssh-keygen bash ss ip setfacl getfacl flock systemctl runuser setpriv rsync mount chpasswd useradd groupadd groupdel usermod',
        'gpu': 'nvidia-smi nvidia-cuda-mps-control nvidia-cuda-mps-server',
    }
    for tool in names[section].split():
        entries[tool] = bool(shutil.which(tool))
    if section == 'build':
        entries['Python 3.11.4+ with tarfile.data_filter'] = sys.version_info >= (3, 11, 4) and hasattr(
            __import__('tarfile'), 'data_filter'
        )
        if path:
            entries[ARCHIVE] = path.is_file() and digest(path) == SHA256
    if section == 'runtime':
        for lib in ('crypt', 'cryptography'):
            entries['python:' + lib] = importlib.util.find_spec(lib) is not None
        for tool in ('squeue', 'scontrol', 'sacct', 'sbatch', 'scancel', 'sacctmgr'):
            entries['slurm:' + tool] = Path('/opt/lab-slurm/25.11.9/bin', tool).is_file()
    if section == 'gpu':
        for name in ['cuda', 'nvidia-ml']:
            entries[name] = bool(ctypes.util.find_library(name))
    missing = [key for key, v in entries.items() if not v]
    print(section, 'missing: ' + ', '.join(missing) if missing else 'ok')
    return not missing


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('section', choices=['build', 'runtime', 'gpu'])
    p.add_argument('--archive', type=Path)
    opt = p.parse_args()
    sys.exit(not check(opt.section, opt.archive))
