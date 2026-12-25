"""Reconcile an already installed, reviewed Git revision. Never learn hashes from a node."""
import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import tempfile

_RE_VARIANT_PREFIX = re.compile(r'^variants/[^/]+/')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def _canonical_source(name):
    return _RE_VARIANT_PREFIX.sub('', name)


def export(site, repo, installed, tag, out):
    import lab
    import release_setup
    from release_agent import canonical, version

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=lab.ROOT, text=True).strip()

    require(version(tag) >= version(installed), 'version rollback')
    commit = git('rev-parse', '--verify', 'refs/tags/' + tag + '^{commit}')
    revision = git('rev-parse', 'HEAD')
    require(revision == git('rev-parse', 'origin/main'), 'refresh and review origin/main')
    require(not git('status', '--porcelain'), 'clean checkout required')
    git('merge-base', '--is-ancestor', commit, revision)
    git('merge-base', '--is-ancestor', 'refs/tags/' + installed, commit)
    out = lab.external(out)
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # Only take build metadata. Never replace the node's trust keys or identity.
        release_setup.prepare(site, repo, 1, tag, '00' * 32, root/'plans')
        old = lab.render(root/'old', site, release=installed)
        new = lab.render(root/'new', site, release=tag)
        for role, table in new.items():
            plan = json.loads((root/'plans'/(role+'.json')).read_bytes())
            fixed = {}
            for path, spec in table.items():
                if 'source' not in spec:
                    continue
                if path not in plan['targets']:
                    fixed[path] = [spec['sha256'], int(spec['mode'], 8)]
                else:
                    plan['targets'][path]['previous_render'] = old[role][path]['sha256']
            evidence = dict(repo=repo, node=plan['values']['LOCAL_NODE'], installed=installed,
                            revision=revision, tag=tag, commit=commit, fixed=fixed,
                            values=plan['values'], targets=plan['targets'], manual=plan['manual'])
            path = out/(role+'.json')
            path.write_bytes(canonical(evidence))
            path.chmod(0o600)


def inspect(policy, evidence, api):
    digest = api['digest']
    require(evidence['repo'] == policy['repo'] and evidence['node'] == policy['values']['LOCAL_NODE'],
            'wrong repository or node')
    require(evidence['installed'] == policy['tag'] and
            api['version'](evidence['tag']) >= api['version'](policy['tag']), 'wrong installed tag')
    require(policy['tag'] != evidence['tag'] or policy['commit'] == evidence['commit'], 'retagged release')
    # A former variant can become a manually pinned, byte-identical
    # source when its canonical file is also installed at a protected path.
    promoted = set(policy['targets']) - set(evidence['targets'])
    for path in promoted:
        old = policy['targets'][path]
        source = _canonical_source(old['source'])
        sha = evidence['manual'].get(source)
        require(old['source'].startswith('variants/') and source.endswith('.py') and sha
                and evidence['fixed'].get(path) == [sha, old['mode']],
                'removed targets need manual review')
    require(
        all(
            k in evidence['manual']
            or (k.startswith('variants/') and _canonical_source(k) in evidence['manual'])
            for k in policy['manual']
        ),
        'removed pins need manual review',
    )
    api['check_installed'](policy, metadata_only=True)
    updated = copy.deepcopy(policy)
    if 'values' in evidence:
        for key in ('LOCAL_NODE', 'LOCAL_USER_ROOT'):
            require(evidence['values'][key] == policy['values'][key], 'changed site identity')
        updated['values'] = copy.deepcopy(evidence['values'])
    updated['manual'] = evidence['manual']
    updated['local_revision'] = evidence['revision']
    changes = {}
    for name, (sha, mode) in evidence['fixed'].items():
        p = Path(name)
        meta = p.lstat()
        require(stat.S_ISREG(meta.st_mode) and meta.st_uid == meta.st_gid == 0
                and stat.S_IMODE(meta.st_mode) == mode and digest(p.read_bytes()) == sha,
                'unverified maintenance target ' + name)
    # The fixed-file loop above has verified ownership, type, mode and bytes.
    for name in promoted:
        del updated['targets'][name]
    for name, item in evidence['targets'].items():
        spec = item.copy()
        prior = spec.pop('previous_render')
        p = Path(name)
        directory = p.parent.stat()
        spec['parent'] = [directory.st_dev, directory.st_ino]
        old = policy['targets'].get(name)
        same_source = bool(
            old
            and (
                old['source'] == spec['source']
                or (old['source'].startswith('variants/') and _canonical_source(old['source']) == spec['source'])
            )
        )
        require(
            not old or (same_source and old['mode'] == spec['mode'] and old['parent'] == spec['parent']),
            'changed target identity ' + name,
        )
        before = p.read_bytes()
        if digest(before) != spec['sha256']:
            require(old and digest(before) == prior, 'not the reviewed build ' + name)
            after = before.replace(api['display_version'](policy['tag']).encode(),
                                   api['display_version'](evidence['tag']).encode())
            require(digest(after) == spec['sha256'], 'non-version difference ' + name)
            changes[name] = (before, after, spec['mode'])
        updated['targets'][name] = spec
    api['check_installed'](updated, metadata_only=True)
    return updated, changes


def reconcile(evidence, apply=False):
    api = runpy.run_path('/usr/local/libexec/lab-release-agent.py')
    root = api['ROOT']
    with (root/'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        policy = json.loads((root/'policy.json').read_bytes())
        if policy['web']:
            handoff = api['handoff_lock']()
            fcntl.flock(handoff, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not any((root/f).exists() for f in ('pending','outgoing')), 'unfinished transaction')
        require(api['digest'](Path('/usr/local/libexec/lab-release-agent.py').read_bytes())
                == evidence['manual']['tools/release_agent.py'], 'install reviewed release agent first')
        updated, changes = inspect(policy, evidence, api)
        print('Checked', len(updated['targets']), 'automatic targets,', len(updated['manual']),
              'manual pins,', len(changes), 'version labels')
        if apply:
            api['deploy'](policy, evidence, changes, reviewed=updated)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    build = sub.add_parser('export')
    for key in ('site','repo','installed','tag','out'):
        build.add_argument('--'+key, required=True, type=Path if key in ('site','out') else str)
    check = sub.add_parser('check')
    check.add_argument('manifest', type=Path)
    check.add_argument('--apply', action='store_true')
    args = vars(parser.parse_args())
    if args.pop('action') == 'export':
        export(**args)
    else:
        path = args['manifest']
        st = path.lstat()
        require(os.getuid() == 0 and stat.S_ISREG(st.st_mode) and not st.st_uid
                and not st.st_mode & 0o077 and path.parent.stat().st_uid == 0
                and not path.parent.stat().st_mode & 0o022, 'private root-owned manifest required')
        reconcile(json.loads(path.read_bytes()),args['apply'])
