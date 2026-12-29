"""Host RAM contract for managed batch jobs. Slurm interprets bare sizes as MiB."""

import re

# A 30 MiB cgroup can be exhausted before the managed Python launcher reaches exec.
# This floor is for managed launches only, never for internal reservations or raw Slurm.
LAUNCH_MIN_MIB = 64


def ram_mib(value, *, launch=True):
    text = str(value).strip().upper()
    match = re.fullmatch(r'([1-9][0-9]{0,8})([KMGT]?)', text)
    if not match:
        raise ValueError('Expected a positive integer host RAM size, e.g. 12G or 12288M')
    num, unit = int(match[1]), match[2]
    mib = (
        (num + 1023) // 1024
        if unit == 'K'
        else num * {'': 1, 'M': 1, 'G': 1024, 'T': 1024**2}[unit]
    )
    if launch and mib < LAUNCH_MIN_MIB:
        raise ValueError(
            f'Host RAM {text} means {mib} MiB. Minimum for lab-submit is '
            f'{LAUNCH_MIN_MIB} MiB. Use 12G or 12288M for 12 GiB, or auto.'
        )
    return mib


def normalize(value, nodes=()):
    mib = ram_mib(value)
    import lab_plan

    if any(n not in lab_plan.HARDWARE or mib > lab_plan.HARDWARE[n][4] * 1024 for n in nodes):
        raise ValueError(f'Host RAM {mib} MiB exceeds a target node limit')
    return str(mib // 1024) + 'G' if mib % 1024 == 0 else str(mib) + 'M'
