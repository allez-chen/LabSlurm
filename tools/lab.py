"""Offline assembly only. Never install, chown, change a unit, or use a running daemon."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
import resources
from release_agent import display_version
import topology as topo
from topology import require, external

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'config/site.example.json'
NODES = topo.BASE
NATIVE = (
    'lab-ctl-probe',
    'lab-submit-broker',
    'lab-dispatch-suid',
    'lab-mps-suid',
    'lab-disk-walk',
    'liblab_cuda_hook.so',
    'select_cons_tres.so',
)
SLURM = '25.11.9'
ARCHIVE = 'slurm-' + SLURM + '.tar.bz2'
SHA256 = 'd238138c6c029045f3764b75f142171266992d07f47970e089fae386b1031cdb'
MARK = re.compile(r'@@([A-Z_0-9]+)@@')
_LOCAL_VARS = frozenset(('LOCAL_NODE', 'LOCAL_USER_ROOT'))


def digest(file):
    with file.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def site_config(site):
    config = topo.load(site)
    nodes = topo.inventory(config)
    values = topo.variables(config, nodes)
    values.update(resources.outputs(nodes))
    values.update(resources.dashboard(nodes))
    return nodes, values


def settings(site):
    return site_config(site)[1]


def _read_template(relative):
    p = ROOT / relative
    require(
        not Path(relative).is_absolute()
        and p.resolve() == p
        and p.is_relative_to(ROOT)
        and p.is_file()
        and p.stat().st_nlink == 1,
        'Invalid source ' + str(relative),
    )
    text = p.read_text()
    marks = frozenset(MARK.findall(text)) if p.name.endswith('.in') else frozenset()
    return p, text, marks


def _substitute(relative, is_template, text, marks, vals):
    if is_template:
        missing = marks - vals.keys()
        require(
            not missing,
            'Unknown template variables in ' + relative + ': ' + ', '.join(sorted(missing)),
        )
        text = MARK.sub(lambda m: vals[m[1]], text)
    require(not MARK.search(text), 'Unresolved template in ' + relative)
    return text


def source(relative, vals):
    p, text, marks = _read_template(relative)
    return _substitute(relative, p.name.endswith('.in'), text, marks, vals)


def check_file(path, text):
    line = text.splitlines()[0] if text else ''
    if path.suffix == '.py' or (line.startswith('#!') and 'python' in line):
        compile(text, str(path), 'exec')
    if line.startswith('#!') and 'sh' in line:
        subprocess.run(
            ['/bin/bash', '--noprofile', '--norc', '-n'],
            input=text.encode(),
            check=True,
            env={'PATH': '/usr/bin:/bin'},
        )


# Only reviewed role-specific implementations may share an installation path.
# Remove an exception when consolidating its sources. Never split billing identity.
ROLE_SOURCES = {
    '/etc/slurm/cgroup.conf': ('config/files/slurm/cgroup.conf', 'variants/worker/config/files/slurm/cgroup.conf'),
    '/etc/systemd/system/lab-gpu-activity.service': ('systemd/lab-gpu-activity.service', 'variants/worker/systemd/lab-gpu-activity.service'),
    '/etc/systemd/system/lab-slurm-web.service': ('systemd/lab-slurm-web.service.in', 'variants/standby/systemd/lab-slurm-web.service.in'),
    '/usr/libexec/lab-broker-submit.py': ('src/dispatch/lab-broker-submit.py.in', 'variants/worker-edge/src/dispatch/lab-broker-submit.py.in'),
}


def check_sources(rows):
    sources = {}
    for row in rows:
        if 'source' in row:
            sources.setdefault(row['path'], set()).add(row['source'])
    for path, names in sources.items():
        require(len(names) == 1 or names == set(ROLE_SOURCES.get(path, ())),
                'Unexpected role-specific source: ' + path)
    identity = [row for row in rows if row['path'] == '/opt/lab-slurm/bin/lab_billing_identity.py']
    require(len(identity) == 1 and set(identity[0]['nodes']) == set(NODES)
            and identity[0].get('source') == 'src/policy/lab_billing_identity.py',
            'Every role must share the billing identity implementation')


def layout():
    """Reject malformed layouts before creating any output paths."""
    seen = set()
    rows = topo.read_json(ROOT / 'config/layout.json')
    check_sources(rows)
    for spec in rows:
        kind = set(spec) & {'source', 'build', 'link'}
        require(len(kind) == 1, 'Exactly one of source, build and link is required')
        required = kind | {'path', 'nodes'} | (set() if 'link' in kind else {'mode'})
        require(required == set(spec), 'Unknown or missing layout fields')
        roles = spec['nodes']
        require(type(roles) == list and roles and set(roles) <= set(NODES), 'Unknown installation role')
        path = PurePosixPath(spec['path'])
        require(
            path.root == '/'
            and len(path.parts) > 2
            and '..' not in path.parts
            and str(path) == spec['path'],
            'Invalid installation target',
        )
        require(
            path.parts[1] in ('opt', 'etc', 'usr', 'home', 'lib', 'shared', 'data'),
            'Unexpected installation root',
        )
        if 'link' in kind:
            target = PurePosixPath(spec['link'])
            require(
                target.root == '/'
                and '..' not in target.parts
                and (
                    target == PurePosixPath('/dev/null')
                    or any(
                        target.is_relative_to(prefix) for prefix in ('/opt/lab-slurm', '/shared/tools')
                    )
                ),
                'Invalid link',
            )
        else:
            require(
                re.fullmatch('0o[0-7]{3,4}', spec['mode']) and int(spec['mode'], 8) & 0o022 == 0,
                'Unsafe file mode',
            )
        for role in roles:
            require((role, path) not in seen, 'Duplicate target')
            seen.add((role, path))
        yield spec


def render(directory, site=None, release=None):
    """Build a non-privileged file tree. Links and intended modes remain metadata only."""
    directory = external(directory)
    ns, values = site_config(site)
    values["RELEASE_VERSION"] = display_version(release) if release else "dev"
    require(not directory.exists(), 'Use a new output directory')
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw_cache = {}
    rendered_cache = {}
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix='.render-') as tmp:
        dest = Path(tmp)
        entries = {n.slot: {} for n in ns}
        for spec in layout():
            path = PurePosixPath(spec['path'])
            rel_target = path.relative_to('/')
            for n in ns:
                if n.role not in spec['nodes']:
                    continue
                role = n.slot
                require(
                    role in entries and str(path) not in entries[role],
                    'Unknown role or duplicate target',
                )
                row = {k: v for k, v in spec.items() if k != 'nodes'}
                if 'source' in row:
                    src_rel = row['source']
                    if src_rel not in raw_cache:
                        raw_cache[src_rel] = _read_template(src_rel)
                    src_path, raw_text, marks = raw_cache[src_rel]
                    local_key = (n.name, n.user_root) if (marks & _LOCAL_VARS) else None
                    cache_key = (src_rel, path.suffix, local_key)
                    d = dest / role / rel_target
                    if cache_key in rendered_cache:
                        data_bytes, sha = rendered_cache[cache_key]
                    else:
                        node_vals = (
                            dict(values, LOCAL_NODE=n.name, LOCAL_USER_ROOT=n.user_root)
                            if local_key is not None
                            else values
                        )
                        text = _substitute(src_rel, src_path.name.endswith('.in'), raw_text, marks, node_vals)
                        check_file(d, text)
                        data_bytes = text.encode('utf-8')
                        sha = hashlib.sha256(data_bytes).hexdigest()
                        rendered_cache[cache_key] = (data_bytes, sha)
                    d.parent.mkdir(parents=True, exist_ok=True)
                    d.write_bytes(data_bytes)
                    d.chmod(0o700 if int(row['mode'], 8) & 0o111 else 0o600)
                    row['sha256'] = sha
                elif 'build' in row:
                    require(row['build'] in NATIVE, 'Unknown native target')
                else:
                    require(
                        row['link'].startswith(('/opt/lab-slurm/', '/shared/tools/', '/dev/null')),
                        'Unexpected link',
                    )
                entries[role][str(path)] = row
        for sub in ('src/native', 'slurm/cons_tres'):
            for p in sorted((ROOT / sub).iterdir()):
                if not p.is_file() or not p.name.removesuffix('.in').endswith(('.c', '.cc', '.h', '.cu')):
                    continue
                d = dest / 'build-input' / sub / p.name.removesuffix('.in')
                d.parent.mkdir(exist_ok=True, parents=True)
                d.write_text(source(str(p.relative_to(ROOT)), values))
        (dest / 'manifest.json').write_text(json.dumps(entries, indent=2, sort_keys=True) + '\n')
        dest.rename(directory)
    return entries


def prepare(upstream, rendered, work):
    """Make a fresh patched Slurm source tree from the exact vendor release."""
    import tarfile

    # Copy to a private file while verifying. Never reopen the caller's path for extraction.
    with tempfile.TemporaryFile(dir=work) as checked, upstream.open('rb') as handle:
        shutil.copyfileobj(handle, checked)
        checked.seek(0)
        require(
            hashlib.file_digest(checked, 'sha256').hexdigest() == SHA256,
            'Slurm source checksum mismatch',
        )
        checked.seek(0)
        with tarfile.open(fileobj=checked, mode='r:bz2') as f:
            f.extractall(work, filter='data')
    src = work / ('slurm-' + SLURM)
    subprocess.run(
        [
            '/usr/bin/patch',
            '--batch',
            '--forward',
            '--fuzz=0',
            '-p1',
            '-i',
            str(ROOT / 'slurm/cons-tres.patch'),
        ],
        cwd=src,
        check=True,
    )
    subprocess.run(
        ['/usr/bin/patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(ROOT / 'slurm/mps-exit.patch')],
        cwd=src, check=True,
    )
    subprocess.run(
        ['/usr/bin/patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(ROOT / 'slurm/qos-runtime.patch')],
        cwd=src, check=True,
    )
    subprocess.run(
        ['/usr/bin/patch', '--batch', '--forward', '--fuzz=0', '-p1', '-i', str(ROOT / 'slurm/audit-rpc.patch')],
        cwd=src, check=True,
    )
    target = src / 'src/plugins/select/cons_tres'
    for name in ('job_test.c', 'job_resources.c', 'select_cons_tres.c'):
        file = target / name
        file.write_text(
            '/* Modified by the LabSlurm project, 2026-12-16: placement and retry integration. */\n'
            + file.read_text()
        )
    for h in (rendered / 'build-input/slurm/cons_tres').glob('*.h'):
        require(not (target / h.name).exists(), 'Unexpected upstream header collision')
        shutil.copyfile(h, target / h.name)
    return src


def build(out, site, upstream, jobs=2, release=None):
    out = external(out)
    require(not out.exists(), 'New output directory required')
    require(1 <= jobs <= 16, 'Choose 1–16 build jobs')
    upstream = external(upstream)
    require(digest(upstream) == SHA256, 'Slurm source checksum mismatch')
    render(out, site, release)
    env = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'HOME': str(out), 'LANG': 'C'}

    def run(cwd, *cmd):
        subprocess.run([str(x) for x in cmd], check=True, cwd=cwd, env=env)

    tree = prepare(upstream, out, out)
    obj = out / 'build'
    obj.mkdir()
    run(
        obj,
        tree / 'configure',
        '--prefix=/opt/lab-slurm/' + SLURM,
        '--disable-dependency-tracking',
        '--disable-debug',
        '--without-munge',
        '--without-hdf5',
    )
    run(obj, 'make', '-j' + str(jobs), '-C', 'src/common')
    run(obj, 'make', '-C', 'src/api', 'version.map')
    run(obj, 'make', '-j' + str(jobs), '-C', 'src/api', 'libslurm.la')
    plugin = 'src/plugins/select/cons_tres'
    run(obj, 'make', '-j' + str(jobs), '-C', plugin)
    bin = out / 'artifacts'
    bin.mkdir()
    shutil.copyfile(obj / plugin / '.libs/select_cons_tres.so', bin / 'select_cons_tres.so')
    run(obj, 'make', '-C', 'src/api', 'full_version.map')
    run(obj, 'make', '-j' + str(jobs), '-C', 'src/api', 'libslurmfull.la')
    run(obj, 'make', '-j' + str(jobs), '-C', 'src/slurmd/slurmd', 'slurmd')
    # libtool's top-level slurmd can be a non-relocatable shell launcher.
    daemon = obj / 'src/slurmd/slurmd'
    source = daemon / '.libs/slurmd'
    if not source.is_file():
        source = daemon / 'slurmd'
    require(source.read_bytes()[:4] == b'\x7fELF', 'Missing native slurmd binary')
    shutil.copyfile(source, bin / 'slurmd')
    (bin / 'slurmd').chmod(0o755)
    dynamic = subprocess.check_output(['readelf', '-d', bin / 'slurmd'], text=True, env=env)
    require(str(obj) not in dynamic and '/opt/lab-slurm/' + SLURM + '/lib/slurm' in dynamic,
            'slurmd must resolve the installed Slurm libraries without the build directory')
    version = subprocess.check_output(
        [bin / 'slurmd', '-V'], text=True, timeout=10,
        env=dict(env, LD_LIBRARY_PATH=str(obj / 'src/api/.libs')))
    require(version.strip() == 'slurm ' + SLURM, 'Unexpected staged slurmd version')
    run(obj, 'make', '-j' + str(jobs), '-C', 'src/slurmctld', 'slurmctld')
    run(obj, 'make', '-j' + str(jobs), '-C', 'src/plugins/priority/multifactor')
    controller = obj / 'src/slurmctld/.libs/slurmctld'
    if not controller.is_file():
        controller = obj / 'src/slurmctld/slurmctld'
    for binary in (controller, obj / 'src/plugins/priority/multifactor/.libs/priority_multifactor.so'):
        require(binary.read_bytes()[:4] == b'\x7fELF', 'Missing native controller artifact')
        shutil.copyfile(binary, bin / binary.name)
        (bin / binary.name).chmod(0o755)
    version = subprocess.check_output([bin / 'slurmctld','-V'],text=True,timeout=10,
                                      env=dict(env,LD_LIBRARY_PATH=str(obj/'src/api/.libs')))
    require(version.strip() == 'slurm ' + SLURM,'Unexpected controller version')
    native = out / 'build-input/src/native'
    common = [
        '-Wall',
        '-Werror=implicit-function-declaration',
        '-fstack-protector-strong',
        '-O2',
        '-D_FORTIFY_SOURCE=2',
        '-Wl,-z,relro,-z,now',
    ]
    for name in ('lab-submit-broker', 'lab-dispatch-suid', 'lab-mps-suid'):
        run(native, 'cc', *common, '-fPIE', '-pie', name + '.c', '-o', bin / name)
    run(
        native,
        'c++',
        '-std=c++17',
        '-O2',
        '-Wall',
        '-fPIE',
        '-pie',
        'lab-disk-walk.cc',
        '-o',
        bin / 'lab-disk-walk',
    )
    run(
        native,
        'cc',
        *common,
        '-fPIC',
        '-shared',
        'lab_cuda_hook.c',
        '-ldl',
        '-pthread',
        '-o',
        bin / 'liblab_cuda_hook.so',
    )
    run(
        native,
        'cc',
        *common,
        '-fPIE',
        '-pie',
        '-I' + str(obj),
        '-I' + str(obj / 'slurm'),
        '-I' + str(tree),
        '-I/usr/include/dbus-1.0',
        '-I/usr/lib/'
        + subprocess.check_output(['/usr/bin/gcc', '-print-multiarch'], text=True).strip()
        + '/dbus-1.0/include',
        'controller_probe.c',
        '-L' + str(obj / 'src/api/.libs'),
        '-Wl,-rpath,/opt/lab-slurm/' + SLURM + '/lib',
        '-lslurm',
        '-o',
        bin / 'lab-ctl-probe',
    )
    # The daemon is a reviewed manual install, never a role auto-update target.
    artifacts = (*NATIVE, 'slurmd', 'slurmctld', 'priority_multifactor.so')
    for name in artifacts:
        require((bin / name).is_file() and not (bin / name).stat().st_mode & 0o6000, 'Invalid artifact')
    (out / 'SHA256SUMS').write_text(
        ''.join(f'{digest(bin/name)}  artifacts/{name}\n' for name in artifacts)
    )
    print('Verified build outputs:', len(artifacts))


def main():
    arg = argparse.ArgumentParser(description=__doc__)
    arg.add_argument('action', choices=('check', 'render', 'build', 'convert-site'))
    arg.add_argument('--site', type=Path)
    arg.add_argument('--out', type=Path)
    arg.add_argument('--upstream', type=Path)
    arg.add_argument('--jobs', type=int, default=2)
    arg.add_argument('--release', help='Installed release tag for generated documentation')
    a = arg.parse_args()
    os.umask(0o077)
    if a.action == 'check':
        with tempfile.TemporaryDirectory() as tmp:
            result = render(Path(tmp) / 'dry-run', a.site, a.release)
            print(
                'Validated',
                sum(map(len, result.values())),
                'file and link mappings for',
                len(result),
                'roles',
            )
    elif not a.out:
        arg.error('--out is required')
    elif a.action == 'convert-site':
        if not a.site:
            arg.error('--site is required')
        site_config(a.site)
        data = topo.load(a.site)
        topo.inventory(data)
        path = external(a.out)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open('x') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write('\n')
    elif a.action == 'render':
        render(a.out, a.site, a.release)
    elif a.upstream:
        build(a.out, a.site, a.upstream, a.jobs, a.release)
    else:
        arg.error('--upstream is required')


if __name__ == '__main__':
    main()
