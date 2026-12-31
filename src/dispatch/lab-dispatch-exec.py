#!/usr/bin/env python3
import hashlib, hmac, json, os, pwd, sys, time
from pathlib import Path
import re

sys.path.insert(0, '/usr/libexec')
sys.path.insert(0, '/opt/lab-slurm/bin')
try:
    import lab_launch_trace as trace
except ImportError:
    trace = None
phase = 'dispatch'
MAX_QUEUE_HORIZON = 30 * 86400


def mark(stage, reason='ok'):
    if trace is not None:
        trace.mark(stage, reason)


KEY_PATH = Path("/etc/slurm/dispatch_hmac.key")


def launches_mps(cmd):
    """Match the broker's launcher grammar, not arbitrary training arguments."""
    i = 0
    if cmd and cmd[0] == '/opt/lab-slurm/bin/lab-pool-exec' and '--' in cmd:
        i = cmd.index('--') + 1
    if i < len(cmd) and cmd[i] in ('env', '/usr/bin/env', '/bin/env'):
        i += 1
        while i < len(cmd) and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', cmd[i]):
            i += 1
    return i < len(cmd) and cmd[i] == '/opt/lab-slurm/bin/lab-shared-mps'


def cpu_isolated(env, devices=Path('/dev')):
    """Verify Slurm device confinement as the target user before exec."""
    if os.geteuid() == 0 or any(env.get(k) for k in ('SLURM_JOB_GPUS', 'SLURM_STEP_GPUS')):
        return False
    # An empty CUDA_VISIBLE_DEVICES is only a hint. Refuse launch if any
    # physical adapter can actually be opened with these credentials.
    for dev in devices.iterdir():
        if not re.fullmatch(r'nvidia[0-9]+', dev.name):
            continue
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW)
        except PermissionError:
            continue
        except OSError:
            return False
        os.close(fd)
        return False
    env.update(CUDA_VISIBLE_DEVICES='', NVIDIA_VISIBLE_DEVICES='void')
    for name in ('CUDA_MPS_PIPE_DIRECTORY', 'CUDA_MPS_LOG_DIRECTORY', 'GPU_DEVICE_ORDINAL'):
        env.pop(name, None)
    return True


def main():
    global phase
    import lab_route as route

    if len(sys.argv) != 3:
        sys.stderr.write("Usage: lab-dispatch-suid <payload_b64> <sig_hex>\n")
        sys.exit(2)
    payload_b64, sig_hex = sys.argv[1], sys.argv[2]
    phase = "signature"
    key = KEY_PATH.read_text(encoding="utf-8").strip().encode("utf-8")
    expected = hmac.new(key, payload_b64.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig_hex):
        sys.stderr.write("lab-dispatch-suid: invalid HMAC signature\n")
        sys.exit(1)

    phase = 'payload'
    if not payload_b64.startswith('gAAAA'):
        sys.exit("unsealed dispatch format")
    req = json.loads(route.unpack(key, b"lab/job/v2", payload_b64))
    if req.get("v") != 2:
        sys.exit("invalid dispatch format")

    phase = 'node'
    local_node = route.local()
    if os.environ.get('SLURMD_NODENAME') != local_node:
        sys.exit("unexpected Slurm execution node")
    if req.get('v') == 2:
        import lab_edit
        import lab_input_check

        # A whole-GPU amendment may remove MPS arguments from a legacy payload.
        dependencies = lab_input_check.manifest(req)
        job = os.environ.get('SLURM_JOB_ID', '')
        # Only an authenticated amendment to this exact sealed job may
        # replace placement or extend the active pending queue horizon.
        admin_token = lab_edit.admin(job)
        lab_edit.apply_edit(req, admin_token, job, local_node, key, sig_hex)
        if admin_token.startswith(lab_edit.PREFIX):
            req['exp'] = max(float(req.get('exp', 0)), time.time() + MAX_QUEUE_HORIZON)

    phase = 'expired'
    if time.time() > float(req.get("exp", 0)):
        sys.stderr.write("lab-dispatch-suid: dispatch token expired\n")
        sys.exit(1)
    phase = 'node'
    targets = req.get("targets")
    if isinstance(targets, dict) and targets:
        if not local_node or local_node not in targets:
            sys.stderr.write(
                f"lab-dispatch-suid: node {local_node!r} not in allowed targets {sorted(targets)}\n"
            )
            sys.exit(1)
        tinfo = targets[local_node]
        target_user = str(tinfo["user"])
        target_uid = int(tinfo["uid"])
    else:
        target_node = str(req["node"])
        if local_node and local_node != target_node:
            sys.stderr.write(f"lab-dispatch-suid: node mismatch ({local_node} != {target_node})\n")
            sys.exit(1)
        target_user = str(req["target_user"])
        target_uid = int(req["target_uid"])

    if req.get('v') == 2:
        phase = 'storage'
        import lab_storage_gate as gate
        storage = set(req.get('storage_hosts', ())) | gate.dependencies(req)
        if gate.unavailable(storage):
            sys.exit('LabSlurm: shared storage unavailable at launch. Training not started.')
    phase = 'identity'
    if not (1000 <= target_uid < 60000):
        sys.stderr.write("lab-dispatch-suid: forbidden target uid\n")
        sys.exit(1)

    pw = pwd.getpwuid(target_uid)
    if pw.pw_name != target_user:
        sys.stderr.write("lab-dispatch-suid: target user/uid mismatch on local host\n")
        sys.exit(1)

    primary_user = str(req.get("primary_user", target_user))
    out_tmpl = str(req.get("output", "") or "")
    cwd_req = str(req.get("cwd", "") or "")
    cmd = req.get("cmd")
    phase = 'dispatch'
    if not isinstance(cmd, list) or not cmd:
        sys.stderr.write("lab-dispatch-suid: empty command\n")
        sys.exit(1)

    phase = 'binding'
    # Ownership is re-evaluated before a credential switch, including local jobs.
    if req.get('v') == 2:
        try:
            route.verify_target(req, local_node, pw)
            # Only the controller-managed binding table can establish a
            # shared home. Never infer one from a node-local login name.
            shared_home = primary_user in json.loads(route.BINDINGS.read_bytes())['users']
        except (ValueError, KeyError, TypeError, OSError) as e:
            abort('binding', e, 126)
    phase = 'identity'
    os.initgroups(pw.pw_name, pw.pw_gid)
    os.setresgid(pw.pw_gid, pw.pw_gid, pw.pw_gid)
    os.setresuid(pw.pw_uid, pw.pw_uid, pw.pw_uid)
    if os.getresuid() != (pw.pw_uid,) * 3 or os.getresgid() != (pw.pw_gid,) * 3:
        abort('identity', 'local credential transition failed', 126)
    phase = 'environment'
    os.umask(0o027)
    uid = str(pw.pw_uid)
    job_id = os.environ.get('SLURM_JOB_ID', '0')
    os.environ.update(
        USER=pw.pw_name,
        LOGNAME=pw.pw_name,
        HOME=pw.pw_dir,
        LAB_PRIMARY_USER=primary_user,
        SLURM_JOB_USER=pw.pw_name,
        SLURM_JOB_UID=uid,
        SLURM_JOB_GID=str(pw.pw_gid),
    )
    origin = req.get('origin', {}).get('user', primary_user)

    def translate(path):
        origin_home = '/home/' + origin
        if path == origin_home or path.startswith(origin_home + '/'):
            return pw.pw_dir + path[len(origin_home) :]
        return path

    def translate_arg(arg):
        key, eq, value = arg.partition('=')
        if eq and key in ('LAB_INPUT_FILES_V1', 'LAB_OUTPUT_PARENTS_V1'):
            return key + '=' + json.dumps([translate(name) for name in json.loads(value)], separators=(',', ':'))
        if eq and key in ('LAB_MPS_EXTRA_DIRS', 'LAB_MPS_SHARED_READ'):
            return key + '=' + ':'.join(translate(v) for v in value.split(':'))
        if eq and (key.startswith('--') or key == 'LAB_MPS_OUT_DIR'):
            return key + '=' + translate(value)
        return translate(arg)

    cmd = [translate_arg(v) for v in cmd]
    restored = route.environment(req.get('environment', {}))
    for k in ('PATH', 'PYTHONPATH', 'LD_LIBRARY_PATH', 'CONDA_PREFIX', 'VIRTUAL_ENV'):
        if k in restored:
            restored[k] = ':'.join(translate(x) for x in restored[k].split(':'))
    if restored.get('PATH'):
        restored['PATH'] = restored['PATH'] + ':' + os.environ['PATH']
    if restored.get('LD_LIBRARY_PATH'):
        os.environ['LAB_JOB_LIB_PATH'] = restored['LD_LIBRARY_PATH']
    phase = 'cwd'
    target_cwd = translate(cwd_req)
    if not os.path.isabs(target_cwd):
        abort('cwd', 'expected an absolute path', 126, pw)
    try:
        os.chdir(target_cwd)
    except OSError as e:
        abort('cwd', e, 126, pw)
    os.environ['PWD'] = os.getcwd()
    os.environ['SLURM_SUBMIT_DIR'] = os.getcwd()
    phase = 'output'
    if not out_tmpl:
        out_tmpl = 'slurm-%j.out' if req.get('v') == 2 else '/shared/logs/slurm-%j.out'
    replacements = {
        '%': '%',
        'j': job_id,
        'J': job_id,
        'A': job_id,
        'x': req.get('name', 'job').replace('/', '_'),
        'N': local_node,
        'u': pw.pw_name,
        'n': '0',
        't': '0',
    }
    path = re.sub(r'%([%jJAxNunt])', lambda m: replacements[m[1]], translate(out_tmpl))
    route_notes = []
    # Stable for one sealed submission, including a requeue of that submission.
    instance = hashlib.sha256(payload_b64.encode('ascii')).hexdigest()[:24]
    routed = [target_cwd, path]
    if req.get("v") == 2:
        routed.extend(translate(v) for v in gate.paths(req) if v)
        phase = 'health'
        if not gate.drain.node_ready(local_node):
            sys.exit("LabSlurm: local health unavailable at launch. Training not started.")
        phase = 'storage'
        try:
            gate.verify_routes(routed, local_node)
        except (gate.StorageUnavailable, OSError, ValueError) as e:
            abort(phase, e, 126, pw)
    if cmd[:2] == ['/opt/lab-slurm/bin/lab-pool-exec', '--out-dir']:
        # Older queued payloads did not carry a routing mode.
        cmd.insert(1, '--explicit-only')
    if (cmd[:1] == ['/opt/lab-slurm/bin/lab-pool-exec'] and len(cmd)>1
            and cmd[1] in ('--local-first','--explicit-only')):
        phase = 'route'
        import lab_output

        try:

            def expand(item):
                return re.sub(r'%([%jJAxNunt])', lambda m: replacements[m[1]], item)

            cmd, route_notes = lab_output.prepare(
                cmd, path, primary_user, local_node, job_id, restored, expand,
                instance=instance, routed=routed, shared_home=shared_home
            )
        except (ValueError, OSError, gate.StorageUnavailable) as e:
            abort(phase, e, 126, pw)
    try:
        if req.get('v') == 2:
            phase = 'storage'
            gate.verify_routes(routed, local_node, fresh=True)
        phase = 'output'
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOCTTY, 0o640)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        if fd > 2:
            os.close(fd)
    except (OSError, ValueError, gate.StorageUnavailable) as e:
        abort(phase, e, 126, pw)
    # Nothing from the submitter's environment is used while privileged.
    # Observation is optional; never delay exec for a missing collector.
    try:
        import lab_failure

        lab_failure.register(job_id, path)
    except Exception:
        pass
    if route_notes:
        print('[lab-pool] ' + ', '.join(route_notes), file=sys.stderr, flush=True)
    phase = 'input'
    try:
        lab_input_check.check_launch(dependencies, translate)
    except (OSError, ValueError) as exc:
        abort('input', exc, 126, pw)
    # Only a new, signed Auto launch may opt into following its own cpuset.
    # This runs after the permanent identity switch. A custom pin is never widened.
    if req.get('v') == 2 and req.get('cpu_auto') is True:
        try:
            import lab_cpu

            lab_cpu.follow_cpuset(job_id, local_node)
        except Exception as exc:
            print('[lab-cpu] fixed fallback:', type(exc).__name__, file=sys.stderr)
    os.environ.update(restored)
    # The MPS inner launcher creates its own private defaults after the UID switch.
    mps = launches_mps(cmd)
    _, extra_dirs, typed = dependencies
    if mps and typed and extra_dirs:
        # Keep declared input directories distinct from routed MPS output scopes.
        os.environ[lab_input_check.DIRECTORIES] = json.dumps([translate(p) for p in extra_dirs])
    if not mps:
        try:
            private = route.cache_root(job_id)
            if private:
                route.local_caches(os.environ, private)
        except OSError as exc:
            print('[lab-cache] local defaults unavailable:', type(exc).__name__, file=sys.stderr)
    count = req.get('gpu_count', 1)
    if req.get('cpu_only') or count == 0:
        phase = 'command'
        if req.get('cpu_only') is not True or count != 0 or mps or not cpu_isolated(os.environ):
            mark(phase, 'mapping')
            print('[lab-cpu] GPU isolation unavailable. Command not started.', file=sys.stderr)
            sys.exit(126)
    if count > 1:
        phase = 'multigpu'
        import lab_launch_trace
        width = req.get('multi_widths',{}).get(local_node,0)
        if width and not lab_launch_trace.check_shares(job_id,local_node,count,width):
            result='mapping'
        else:
            result = lab_launch_trace.preflight(count, req.get('check_nccl') is True)
        if result:
            mark(phase, result)
            print('[lab-gpu-check] ' + result, file=sys.stderr, flush=True)
            sys.exit(126)
    phase = 'command'
    mark('acl' if mps else 'exec')
    try:
        os.execvp(cmd[0], cmd)
    except FileNotFoundError as e:
        abort('command', e, 127)
    except (OSError, ValueError) as e:
        abort('command', e, 126)


def abort(stage, exc, code, pw=None):
    reason = trace.failure(exc) if trace and isinstance(exc, Exception) else 'reject'
    mark(stage, reason)
    import syslog

    job = os.environ.get('SLURM_JOB_ID', '0')
    msg = f'[lab-dispatch] job={job} {stage}: {exc}'
    print(msg, file=sys.stderr, flush=True)
    kind = 'env' if isinstance(exc, (FileNotFoundError, NotADirectoryError)) else 'access'
    if stage in ('route', 'storage'):
        kind = reason
    syslog.openlog('lab-dispatch-status', syslog.LOG_PID, syslog.LOG_AUTHPRIV)
    syslog.syslog(syslog.LOG_ERR, f'job={job} stage={stage} class={kind}')
    if pw is not None and job.isdigit() and os.geteuid() == pw.pw_uid:
        try:
            d = Path(pw.pw_dir) / '.local/state/lab-slurm'
            d.mkdir(parents=True, mode=0o700, exist_ok=True)
            fd = os.open(
                d / f'{job}.error', os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, 'a') as log:
                log.write(msg + '\n')
        except OSError:
            pass
    raise SystemExit(code)


if __name__ == '__main__':
    try:
        main()
    except SystemExit as exc:
        if exc.code and exc.code not in (126, 127):
            mark(phase, 'reject')
        raise
    except Exception as exc:
        if trace:
            mark(phase, trace.failure(exc))
        raise
