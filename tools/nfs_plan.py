"""Prepare an fstab candidate for the site's shared NFS data. Never mounts or reloads anything."""

import argparse
import json
import os
from pathlib import Path
import re


def endpoints(nodes, node):
    """An NFS target must map to exactly one canonical export. Local bind mounts stay local."""
    if node not in {n.name for n in nodes}:
        raise ValueError('Unknown client node')
    import topology

    result = {}
    for host in nodes:
        if host.slot not in topology.POOLS or host.name == node:
            continue
        suffix = '/slurm_shared' if host.slot == 'head' else '/slurm_shared_pool'
        src = host.ip + ':' + host.data_mount + suffix
        result['/shared_pools/' + topology.POOLS[host.slot]] = src
        if host.slot == 'head':
            result['/shared'] = src
    return result


def candidate(text, expected):
    if not expected:
        raise ValueError('No remote data paths configured')
    result, seen, changed = [], set(), []
    for line in text.splitlines(keepends=True):
        fields = list(re.finditer(r'\S+', line))
        if len(fields) < 2 or line.lstrip().startswith('#') or fields[1][0] not in expected:
            result.append(line)
            continue
        target = fields[1][0]
        if (
            target in seen
            or len(fields) < 4
            or fields[0][0] != expected[target]
            or fields[2][0] not in ('nfs', 'nfs4')
        ):
            raise ValueError('Ambiguous or unexpected export for ' + target)
        seen.add(target)
        opts = fields[3][0].split(',')
        choices = [o for o in opts if o in ('soft', 'softerr', 'hard')]
        if (
            'ro' in opts
            or 'rw' not in opts
            or len(choices) > 1
            or any(o in opts for o in ('softreval', 'nosharecache'))
        ):
            raise ValueError('Review nonstandard mount policy for ' + target)
        if choices and choices[0] != 'hard':
            opts[opts.index(choices[0])] = 'hard'
            line = line[: fields[3].start()] + ','.join(opts) + line[fields[3].end() :]
            changed.append(target)
        result.append(line)
    if set(expected) != seen:
        raise ValueError('Missing required NFS paths')
    return ''.join(result), changed


def main():
    import topology

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, required=True)
    parser.add_argument('--node', required=True)
    parser.add_argument('--input', type=Path, default=Path('/etc/fstab'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    ns = topology.inventory(topology.load(args.site))
    expected = endpoints(ns, args.node)
    source = topology.external(args.input)
    data, changes = candidate(source.read_bytes().decode(), expected)
    dst = topology.external(args.out)
    with os.fdopen(
        os.open(dst, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb'
    ) as f:
        f.write(data.encode())
    print(json.dumps(dict(changed=changes, verified=len(expected), live_mounts_changed=False)))


if __name__ == '__main__':
    main()
