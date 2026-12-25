"""Job-scoped startup hook. Do not import training frameworks at interpreter startup."""
from importlib.machinery import PathFinder
import os
import sys


def previous_site():
    home = os.path.realpath(os.path.dirname(__file__))
    paths = [p for p in sys.path if os.path.realpath(p or '.') != home]
    spec = PathFinder.find_spec('sitecustomize', paths)
    if spec and spec.loader:
        from importlib.util import module_from_spec
        mod = module_from_spec(spec)
        sys.modules['sitecustomize'] = mod
        spec.loader.exec_module(mod)


def nested_python():
    """Preserve the hook across wrappers that clear PYTHONPATH before re-exec."""
    import functools
    import subprocess

    hook = os.path.dirname(os.path.realpath(__file__))
    original = subprocess.Popen.__init__

    @functools.wraps(original)
    def launch(self, args, *positional, **kwargs):
        if (not positional and not kwargs.get('shell') and not kwargs.get('executable')
                and isinstance(args, (list, tuple)) and args and args[0] == sys.executable):
            env = kwargs.get('env')
            if env is None:
                env = os.environ
            if (env.get('LAB_FAST_LOGS') == '1' and env.get('SLURM_JOB_ID') == os.getenv('SLURM_JOB_ID')
                    and not env.get('PYTHONPATH')):
                kwargs['env'] = dict(env, PYTHONPATH=hook)
        return original(self, args, *positional, **kwargs)

    subprocess.Popen.__init__ = launch


def enable():
    if (os.geteuid() == 0 or os.getuid() != os.geteuid()
            or os.environ.get('LAB_FAST_LOGS') != '1'
            or not os.environ.get('SLURM_JOB_ID', '').isdigit()):
        return
    if PathFinder not in sys.meta_path or any(isinstance(x, LogImports) for x in sys.meta_path):
        return
    import lab_log_cache
    lab_log_cache.install()
    nested_python()
    sys.meta_path.insert(sys.meta_path.index(PathFinder), LogImports())


MODULES = {'tensorboard.summary.writer.event_file_writer', 'wandb.sdk.wandb_settings'}


class LogImports:
    def find_spec(self, fullname, path, target=None):
        if fullname not in MODULES:
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if not spec or not hasattr(spec.loader, 'exec_module'):
            return None
        spec.loader = LogLoader(spec.loader)
        return spec


class LogLoader:
    def __init__(self, original):
        self.original = original

    def __getattr__(self, name):
        return getattr(self.original, name)

    def exec_module(self, module):
        self.original.exec_module(module)
        import lab_log_cache
        lab_log_cache.attach(module)


previous_site()
enable()
