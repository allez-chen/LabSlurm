"""Minimal launch telemetry. No job command, user data, paths or exceptions."""

import os, re, socket, sys

STAGES = {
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
SOCK = '/run/lab-failure-events.sock'


def failure(e):
    import errno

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


if __name__ == '__main__':
    mark(*sys.argv[1:])
