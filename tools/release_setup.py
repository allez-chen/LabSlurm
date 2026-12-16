"""Create per-node private rollout plans from a trusted local checkout."""
import argparse
import json
from pathlib import Path
import re
import tempfile
import lab
from release_agent import canonical, digest, version, require

# Never install a new target or execute build tools from a downloaded archive.
AUTO = ('src/dashboard/', 'src/mail/', 'src/commands/', 'src/dispatch/', 'src/policy/',
        'src/telemetry/', 'src/wrappers/', 'docs/')
CRITICAL = {'apply-4gb-shards.py', 'lab-mps-daemons.sh', 'lab-shared-mps',
            'lab-shared-mps-inner', 'lab-mps-python.py', 'lab_storage_acl.py',
            'lab-broker-submit.py', 'lab-dispatch-exec.py', 'lab-elastic', 'lab_elastic.py',
            'lab_cpu_agent.py', 'lab-disk-walk', 'lab-drain', 'lab_drain.py'}


def automatic(name, path):
    rel = re.sub('^variants/[^/]+/', '', name)
    return (rel.startswith(AUTO) and Path(path).name not in CRITICAL
            and path.startswith(('/opt/lab-slurm/', '/usr/libexec/', '/home/AGENTS.md')))


def prepare(site, repo, owner, floor, public, out):
    version(floor)
    require(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo)
            and owner > 0 and len(bytes.fromhex(public)) == 32, 'invalid release identity')
    nodes, values = lab.site_config(site)
    out = lab.external(out)
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as tmp:
        manifest = lab.render(Path(tmp) / 'stage', site, release=floor)
    fixed = {'config/layout.json', 'config/hardware.json', 'tools/lab.py',
             'tools/resources.py', 'tools/topology.py', 'tools/release_agent.py',
             'tools/release_setup.py', 'tools/lab-release.timer', 'tools/lab-release.service'}
    for entries in manifest.values():
        for path, spec in entries.items():
            if 'source' in spec and not automatic(spec['source'], path):
                fixed.add(spec['source'])
    for name in (lab.ROOT / 'release-files.txt').read_text().splitlines():
        if name.startswith(('src/native/', 'slurm/', 'systemd/')):
            fixed.add(name)
    manual = {k: digest((lab.ROOT / k).read_bytes()) for k in fixed}
    for node in nodes:
        targets = {}
        for path, spec in manifest[node.slot].items():
            name = spec.get('source')
            if name and name not in manual:
                targets[path] = dict(source=name, mode=int(spec['mode'], 8), sha256=spec['sha256'])
        policy = dict(repo=repo, owner=owner, public=public, tag=floor,
                      hub=node.slot == 'head', web={'head':8765, 'standby':8766}.get(node.slot, 0),
                      values=dict(values, LOCAL_NODE=node.name, LOCAL_USER_ROOT=node.user_root),
                      targets=targets, manual=manual)
        p = out / (node.slot + '.json')
        p.write_bytes(canonical(policy))
        p.chmod(0o600)
        print(node.slot, len(targets), 'automatic targets')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('site', 'out', 'repo', 'owner', 'floor', 'public'):
        parser.add_argument('--' + arg, required=True,
                            type=Path if arg in ('site', 'out') else int if arg == 'owner' else str)
    prepare(**vars(parser.parse_args()))


if __name__ == '__main__':
    main()
