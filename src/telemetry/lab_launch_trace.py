"""Minimal launch telemetry. No job command, user data, paths or exceptions."""

import os, re, socket, sys

STAGES = {
    'multigpu': '多卡预检',
    'dispatch': '派发参数校验',
    'signature': '签名校验',
    'payload': '派发数据解析',
    'expired': '派发凭据过期',
    'node': '目标节点校验',
    'binding': '账号绑定校验',
    'identity': '本地身份切换',
    'environment': '环境加载',
    'cwd': '工作目录访问',
    'route': '输出目录路由',
    'storage': '共享存储可用性检查',
    'health': '执行节点健康检查',
    'input': '必需输入检查',
    'output': '日志文件打开',
    'command': '启动命令执行',
    'acl': 'MPS 授权与身份切换',
    'python': 'MPS 解释器检查',
    'cache': '缓存目录准备',
    'mps': 'MPS 服务连接',
    'shard': '显存分片校验',
    'setup': 'MPS 运行环境初始化',
    'exec': '用户程序执行交接',
}
ERRORS = {
    'mapping': '分配与可见 GPU 数量或设备映射不一致',
    'cuda': 'CUDA 驱动初始化或设备枚举失败',
    'nccl': 'torchrun 或 NCCL 集合通信预检失败',
    'ok': '',
    'reject': '校验未通过',
    'missing': '路径或程序不存在',
    'access': '访问被拒绝',
    'invalid': '参数或格式错误',
    'io': '文件或设备 I/O 异常',
    'space': '空间或配额不足',
    'busy': '资源暂忙',
    'timeout': '等待超时',
    'error': '未分类异常',
    'failed': '步骤返回非零',
}
# Keep STAGES and ERRORS stable for running collectors which retain open
# descriptors. More specific codes use the cgroup-checked audit channel.
ROUTE_ERRORS = {
    'storage': '共享存储节点健康检查或 NFS 探测未通过',
    'resolve': '无法解析实际存储路径，请检查上级目录和符号链接',
    'mount': '共享存储挂载缺失或类型不符',
    'endpoint': '共享存储服务端与预期不符',
    'pool': '没有满足写入权限和空间要求的输出池',
}
SOCK = '/run/lab-failure-collector.sock'


def failure(e):
    import errno

    # Only fixed codes cross the collector socket. Never include a path or
    # exception text, even when the output file cannot be opened.
    kind = getattr(e, 'launch_error', None)
    if isinstance(kind, str) and kind in ROUTE_ERRORS:
        if kind in ('resolve', 'pool') and isinstance(e.__cause__, OSError):
            cause = failure(e.__cause__)
            if cause != 'error':
                return cause
        return kind
    k = getattr(e, 'errno', None)
    if k in (errno.ENOENT, errno.ENOTDIR):
        return 'missing'
    if k in (errno.EACCES, errno.EPERM):
        return 'access'
    if k in (errno.ENOSPC, errno.EDQUOT):
        return 'space'
    if k in (errno.ESTALE, errno.EIO):
        return 'io'
    if k in (errno.EAGAIN, errno.EBUSY):
        return 'busy'
    if isinstance(e, TimeoutError):
        return 'timeout'
    if isinstance(e, (ValueError, KeyError, TypeError)):
        return 'invalid'
    return 'error'


def mark(stage, kind='ok'):
    try:
        if stage in ('route', 'storage') and kind in ROUTE_ERRORS:
            kind = 'reject'
        job = os.environ.get('SLURM_JOB_ID', '')
        if not re.fullmatch('[1-9][0-9]{0,8}', job) or stage not in STAGES or kind not in ERRORS:
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.settimeout(0.025)
            s.bind(b'\0lab-launch-' + os.urandom(12).hex().encode())
            s.sendto(f'L {job} {stage} {kind}'.encode(), SOCK)
            s.recv(1)
    except Exception:
        pass


def device_check(count, env, driver, mapping=None):
    # Slurm global IDs and container-local CUDA ordinals can differ. Compare
    # cardinality and UUIDs, not the numbers in the two ordinal namespaces.
    import ctypes
    for name in ('SLURM_JOB_GPUS', 'CUDA_VISIBLE_DEVICES'):
        raw = env.get(name)
        if raw is None:
            continue
        ids = [v.strip() for v in raw.split(',')]
        if len(ids) != count or len(set(ids)) != count or not all(ids):
            return 'mapping'
    n = ctypes.c_int()
    if driver.cuInit(0) or driver.cuDeviceGetCount(ctypes.byref(n)):
        return 'cuda'
    if n.value != count:
        return 'mapping'
    uuids = set()
    for i in range(count):
        device, uuid = ctypes.c_int(), ctypes.create_string_buffer(16)
        if driver.cuDeviceGet(ctypes.byref(device), i) or driver.cuDeviceGetUuid(uuid, device):
            return 'cuda'
        uuids.add(uuid.raw)
    if len(uuids) != count:
        return 'mapping'
    slots = env.get('SLURM_JOB_GPUS', '').split(',')
    if mapping and all(k.isdigit() for k in slots):
        import uuid as uid
        expected = {u.lower() for u,row in mapping.items() if str(row['slurm_idx']) in slots}
        if len(expected) == count and expected != {'gpu-'+str(uid.UUID(bytes=u)) for u in uuids}:
            return 'mapping'
    return None


def shard_slots(detail, node, count, width):
    """Check physical placement before CUDA init. Never infer devices from a total."""
    matches = re.findall(r'^\s+Nodes=(\S+)\s+.*?GRES=shard(?::[^:(, ]+)?:(\d+)\(([^)]+)\)', detail, re.M)
    if len(matches) != 1 or matches[0][0] != node or int(matches[0][1]) != count * width:
        return None
    indices = []
    for i,item in enumerate(matches[0][2].split(',')):
        m = re.fullmatch(r'(\d+)/(\d+)', item)
        if not m or int(m[1]) > int(m[2]) or int(m[1]) not in (0,width):
            return None
        if int(m[1]):
            indices.append(str(i))
    return indices if len(indices)==count else None


def check_shares(job,node,count,width):
    import subprocess
    try:
        if not re.fullmatch(r'[1-9][0-9]*',job):
            return False
        raw = subprocess.check_output(
            ['/opt/lab-slurm/25.11.9/bin/scontrol','show','job','-dd',job],
            text=True, timeout=5,stderr=subprocess.DEVNULL)
        indices = shard_slots(raw,node,count,width)
        if indices is None:
            return False
        current = os.getenv('SLURM_JOB_GPUS')
        if current and set(current.split(',')) != set(indices):
            return False
        os.environ['SLURM_JOB_GPUS'] = ','.join(indices)
        return True
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def preflight(count, nccl=False):
    """Run in a bounded child after switching to the target job identity."""
    import subprocess
    import signal
    if not 2 <= count <= 16 or not os.getenv('SLURM_JOB_ID'):
        return 'mapping'
    stages = [(['/usr/bin/python3', '-IB', __file__, '--cuda', str(count)], 25, 'cuda')]
    if nccl:
        stages.append((['python', '-m', 'torch.distributed.run', '--standalone',
                        '--nproc-per-node', str(count), __file__, '--collective'], 90, 'nccl'))
    for cmd, seconds, error in stages:
        try:
            with subprocess.Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL) as proc:
                try:
                    rc = proc.wait(timeout=seconds)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    return 'timeout'
        except OSError:
            return error
        if rc:
            return 'mapping' if error == 'cuda' and rc == 42 else error
    return None


def collective():
    import datetime
    import torch
    import torch.distributed as dist
    local = int(os.environ['LOCAL_RANK'])
    torch.cuda.set_device(local)
    dist.init_process_group('nccl', timeout=datetime.timedelta(seconds=45))
    try:
        value = torch.ones(1, device='cuda')
        dist.all_reduce(value)
        if value.item() != dist.get_world_size():
            raise RuntimeError('NCCL all-reduce mismatch')
    finally:
        dist.destroy_process_group()


if __name__ == '__main__':
    if sys.argv[1:2] == ['--cuda']:
        import ctypes
        import json
        from pathlib import Path
        try:
            mapping = json.loads(Path('/run/lab-slurmd-gres-map.json').read_text()).get('map')
        except (ValueError, OSError, AttributeError):
            mapping = None
        status = device_check(int(sys.argv[2]), os.environ, ctypes.CDLL('libcuda.so.1'), mapping)
        sys.exit(42 if status == 'mapping' else int(bool(status)))
    elif sys.argv[1:] == ['--collective']:
        collective()
    else:
        mark(*sys.argv[1:])
