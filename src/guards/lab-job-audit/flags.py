import subprocess, re

cmd = '/opt/lab-slurm/25.11.9/bin/scontrol'


def get():
    txt = subprocess.check_output([cmd, 'show', 'config'], timeout=8, text=True)
    return {k: v for k, v in re.findall(r'^(DebugFlags|SlurmctldDebug)\s*=\s*(\S+)', txt, re.M)}


cfg = get()
if cfg.get('SlurmctldDebug', '').lower() in ('info', 'error', 'fatal', 'quiet', '0', '1', '2', '3'):
    subprocess.run([cmd, 'setdebug', 'verbose'], timeout=8, check=True)
missing = [
    '+' + f for f in ('AuditRPCs', 'Steps') if f.lower() not in cfg.get('DebugFlags', '').lower().split(',')
]
if missing:
    subprocess.run([cmd, 'setdebugflags', *missing], timeout=8, check=True)
