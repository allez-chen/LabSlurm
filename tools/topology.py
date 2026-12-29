"""Site schema and derived maps shared by the renderer, Slurm and the dashboard."""

from dataclasses import dataclass
from pathlib import Path
import ipaddress
import json
import math
import os
import re
import stat

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'config/site.example.json'
BASE = ('head', 'standby', 'worker', 'edge')
POOLS = {'head': 'p_5090', 'standby': 'p_pro6000', 'worker': 'p_ada'}
NODE_FIELDS = {'slot', 'name', 'hostname', 'ip', 'profile', 'partition', 'data_mount', 'operator'}
SERVICES = ('DISPATCH_UID', 'MPS_UID', 'SLURM_UID')
NAME = r'[A-Za-z_][a-zA-Z0-9_-]{0,31}'
MAX_NODE_GPUS = 16
MAX_CARD_VRAM_GIB = 192
MAX_NODE_CPUS = 256


def require(condition, message):
    if not condition:
        raise ValueError(message)


def external(path):
    p = Path(path).expanduser().resolve()
    require(not p.is_relative_to(ROOT), 'Output and private inputs must live outside the checkout')
    return p


def unique_pairs(items):
    d = dict(items)
    require(len(d) == len(items), 'Duplicate JSON key')
    return d


def read_json(p):
    return json.loads(p.read_text(), object_pairs_hook=unique_pairs)


def private_json(site):
    path = Path(site).expanduser()
    require(not path.is_symlink(), 'Site symlinks are not supported')
    path = external(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(f.fileno())
        require(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.geteuid()
            and not st.st_mode & 0o077
            and st.st_nlink == 1,
            'Expect a private regular site file, mode 0600',
        )
        raw = f.read(1024 * 1024 + 1)
    require(len(raw) <= 1024 * 1024, 'Site configuration too large')
    return json.loads(raw, object_pairs_hook=unique_pairs)


def migrate(old):
    """Convert the flat site format without changing the input or any account."""
    if 'schema' in old:
        return old
    example = read_json(EXAMPLE)
    data = old.copy()
    for item in example['nodes']:
        k = item['slot'].upper()
        item['name'] = data.pop(k, None)
        item['hostname'] = data.pop(k + '_HOST', item['name'])
        item['ip'] = data.pop(k + '_IP', None)
        item['operator'] = data.pop('OP_' + k, None)
        if k in ('WORKER', 'EDGE'):
            item['data_mount'] = data.pop(k + '_MOUNT', None)
    require(data.keys() == example.keys() - {'nodes', 'schema'}, 'Missing or unknown legacy keys')
    return dict(data, nodes=example['nodes'], schema=2)


def mount(value):
    require(
        isinstance(value, str)
        and len(value) < 160
        and re.fullmatch(r'(/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)+', value),
        'Invalid mount',
    )
    return value


def verify_profile(h):
    keys = {
        'gpu_model',
        'gres_type',
        'arch',
        'vram_gib',
        'gpus',
        'sockets',
        'cores_per_socket',
        'threads_per_core',
        'memory_mib',
        'request_limit_gib',
        'compute',
        'placement_compute',
        'weight',
        'billing',
    }
    require(isinstance(h, dict) and h.keys() == keys, 'Incomplete hardware definition')
    for key in ('arch', 'gres_type'):
        require(isinstance(h[key], str) and re.fullmatch('[a-z0-9_]{1,32}', h[key]), 'Bad feature')
    require(
        isinstance(h['gpu_model'], str) and re.fullmatch('[A-Za-z0-9 ._-]{1,40}', h['gpu_model']),
        'Bad model',
    )
    for k in keys - {'billing', 'gpu_model', 'gres_type', 'arch'}:
        require(type(h[k]) == int and 0 < h[k] <= 16777216, 'Invalid hardware number: ' + k)
    require(
        1 <= h['gpus'] <= MAX_NODE_GPUS
        and 8 <= h['vram_gib'] <= MAX_CARD_VRAM_GIB
        and h['vram_gib'] % 4 == 0,
        'Unsupported card layout',
    )
    require(
        h['sockets'] * h['cores_per_socket'] * h['threads_per_core'] <= MAX_NODE_CPUS,
        f'Maximum {MAX_NODE_CPUS} CPUs per node',
    )
    require(h['request_limit_gib'] * 1024 <= h['memory_mib'], 'RAM limit exceeds inventory')
    prices = h['billing']
    require(
        isinstance(prices, dict)
        and prices.keys() == {'gpu', 'cpu', 'mem', 'shard'}
        and all(type(x) in (int, float) and 0 < x < 1e6 and math.isfinite(x) for x in prices.values()),
        'Invalid weights',
    )


@dataclass(frozen=True)
class Node:
    slot: str
    name: str
    hostname: str
    ip: str
    profile: str
    partition: str
    data_mount: str
    operator: str
    user_root: str
    hw: dict

    @property
    def role(self):
        return self.slot if self.slot in BASE else 'edge'

    @property
    def hardware_cpus(self):
        return self.hw['sockets'] * self.hw['cores_per_socket'] * self.hw['threads_per_core']

    @property
    def cpus(self):
        # CPU Auto enumerates the prefix [0, cpus). Reservations are a suffix only.
        return self.hardware_cpus - self.hw.get('reserved_tail', 0)

    @property
    def shards(self):
        return self.hw['vram_gib'] // 4

    @property
    def aliases(self):
        return tuple(dict.fromkeys((self.hostname, self.name)))

    def resources(self):
        h = self.hw
        return dict(
            partition=self.partition,
            gpus=h['gpus'],
            card_vram_gb=h['vram_gib'],
            shards_per_gpu=self.shards,
            max_cpus=self.cpus,
            max_mem_gb=h['request_limit_gib'],
            eff_compute=h['compute'],
            **{k + '_bill': v for k, v in h['billing'].items()},
        )


def inventory(cfg):
    profiles = read_json(ROOT / 'config/hardware.json')
    for name, hw in profiles.items():
        require(re.fullmatch('[a-z][a-z0-9_]{0,29}', name), 'Invalid profile ID')
        verify_profile(hw)
    raw = cfg['nodes']
    require(
        type(raw) == list and 4 <= len(raw) <= 32,
        'Expected four base roles and up to 28 additional compute hosts',
    )
    nodes = {}
    aliases = set()
    parts = {'gpu-all'}
    addresses = {cfg['VIP']}
    net = ipaddress.IPv4Network(cfg['LAN'])
    for row in raw:
        require(
            type(row) == dict
            and NODE_FIELDS == row.keys() - {'user_root', 'cpu_topology'}
            and all(type(v) == str for k, v in row.items() if k != 'cpu_topology'),
            'Invalid node fields',
        )
        require(row['profile'] in profiles, 'Unknown hardware profile')
        user_root = row.get('user_root', '/data' if row['slot'] == 'edge' else row['data_mount'])
        mount(user_root)
        hw = profiles[row['profile']]
        if 'cpu_topology' in row:
            row = row.copy()
            cpu = row.pop('cpu_topology')
            dims = ('sockets', 'cores_per_socket', 'threads_per_core')
            require(type(cpu) == dict and set(cpu) == set(dims) | {'reserved_tail', 'allow_ecores'},
                    'Expected complete CPU topology')
            hw = dict(hw, **{k: cpu[k] for k in dims})
            verify_profile(hw)
            tail = cpu['reserved_tail']
            count = math.prod(hw[k] for k in dims)
            require(type(tail) == int and 0 <= tail < count and type(cpu['allow_ecores']) == bool,
                    'Invalid CPU reservation')
            require(not tail or hw['threads_per_core'] == 1,
                    'CPU suffix reservations require single-threaded cores')
            hw.update(reserved_tail=tail, allow_ecores=cpu['allow_ecores'])
        n = Node(**{**row, 'user_root': user_root}, hw=hw)
        require(
            re.fullmatch('[a-z][a-z0-9_]{0,29}', n.slot)
            and n.slot not in nodes
            and n.slot not in ('build', 'artifacts', 'src', 'manifest'),
            'Invalid or duplicate slot',
        )
        require(
            all(re.fullmatch('[a-z0-9]{1,31}', v) for v in n.aliases)
            and not aliases.intersection(n.aliases),
            'Duplicate or invalid host alias',
        )
        require(
            re.fullmatch('[a-z][a-z0-9_]{0,29}', n.partition) and n.partition not in parts,
            'Use one unique partition per compute node',
        )
        require(re.fullmatch('[A-Za-z0-9_][a-zA-Z0-9_-]{0,31}', n.operator), 'Invalid operator')
        require(n.ip not in addresses, 'Duplicate or VIP address')
        aliases.update(n.aliases)
        parts.add(n.partition)
        addresses.add(n.ip)
        mount(n.data_mount)
        if n.slot in ('head', 'edge'):
            require(n.hostname == n.name, 'This base role requires hostname equal to node ID')
        if n.slot in ('head', 'standby'):
            require(
                n.data_mount == '/data', 'Base pool roots currently require /data on both controllers'
            )
        if n.slot in POOLS:
            require(n.user_root == n.data_mount, 'A pool host must use the data mount as user root')
        if n.user_root != n.data_mount:
            require(
                Path(n.data_mount).parent == Path(n.user_root),
                'Per-user mount must sit directly under its user root',
            )
        nodes[n.slot] = n
    for item in read_json(EXAMPLE)['nodes']:
        base = nodes.get(item['slot'])
        require(
            base and base.profile == item['profile'] and base.partition == item['partition'],
            'Base roles must keep their hardware profile and partition',
        )
    for addr in addresses:
        x = ipaddress.IPv4Address(addr)
        require(
            x in net and x not in (net.network_address, net.broadcast_address),
            'Node or VIP outside LAN',
        )
    # The first four wire positions must match pre-existing MPS job requests.
    return [nodes[k] for k in (*BASE, *sorted(nodes.keys() - set(BASE)))]


def load(site):
    example = read_json(EXAMPLE)
    cfg = private_json(site) if site else example
    require(type(cfg) == dict, 'Expected configuration object')
    cfg = migrate(cfg)
    require(
        cfg.keys() == example.keys() and type(cfg['schema']) == int and cfg['schema'] == 2,
        'Unknown fields or unsupported schema',
    )
    for key, value in cfg.items():
        require(type(value) == type(example[key]), 'Incorrect type for ' + key)
    for key in ('POOL_ALIASES', 'DISPLAY_DEFAULTS'):
        aliases = cfg[key]
        require(
            len(aliases) <= 4096
            and all(type(v) == str and re.fullmatch(NAME, v) for v in [*aliases, *aliases.values()]),
            'Invalid aliases',
        )
    for k in SERVICES:
        require(0 < cfg[k] < 1000, 'Service identity outside the service range')
    require(len({cfg[k] for k in SERVICES}) == len(SERVICES), 'Service identities must be distinct')
    require(2000 <= cfg['FIRST_UID'] < cfg['UID_LIMIT'] <= 60000, 'Invalid account range')
    for k in ('DOMAIN', 'ALT_DOMAIN', 'MAIL_HOST'):
        dns = cfg[k]
        require(
            len(dns) <= 253
            and '.' in dns
            and all(
                re.fullmatch('[a-z0-9][a-z0-9-]{0,62}', part) and not part.endswith('-')
                for part in dns.split('.')
            ),
            'Invalid hostname',
        )
    mount(cfg['OLD_MOUNT'])
    lan = ipaddress.IPv4Network(cfg['LAN'])
    proxy = ipaddress.IPv4Network(cfg['PROXY_NET'])
    require(
        lan.prefixlen == 24 and proxy.prefixlen == 16 and not lan.overlaps(proxy),
        'Expected distinct /24 and /16 networks',
    )
    return cfg


def variables(cfg, ns):
    d = {
        k: (repr(v) if type(v) == dict else str(v))
        for k, v in cfg.items()
        if k not in ('schema', 'nodes')
    }
    for n in ns[: len(BASE)]:
        k = n.slot.upper()
        d[k] = n.name
        d[k + '_IP'] = n.ip
        d[k + '_HOST'] = n.hostname
        d[k + '_MOUNT'] = n.data_mount
    for name, field in [('LAN_PREFIX', 'LAN'), ('PROXY_PREFIX', 'PROXY_NET')]:
        network = ipaddress.IPv4Network(cfg[field])
        d[name] = '.'.join(str(network.network_address).split('.')[: network.prefixlen // 8]) + '.'
    d.update(node_maps(ns))
    return d


def node_maps(ns):
    leader, peer, worker, edge, *more = ns
    order = [peer, leader, worker, edge, *more]
    local = {
        n.name: (
            POOLS[n.slot],
            n.data_mount + ('/slurm_shared' if n == leader else '/slurm_shared_pool'),
        )
        for n in ns
        if n.slot in POOLS
    }
    maps = {
        'NODE_NAMES': tuple(n.name for n in ns),
        'NODE_ORDER': [n.name for n in order],
        'HOST_ALIASES': {a: n.name for n in ns for a in n.aliases},
        'LOCAL_POOLS': local,
        'USER_ROOTS': {n.name: n.user_root for n in ns},
        'NODE_IPS': {n.name: n.ip for n in ns},
        'IP_NODES': {n.ip: n.name for n in ns},
        'HOST_IPS': {n.hostname: n.ip for n in ns},
        'NODE_PART': {n.name: n.partition for n in order},
        'PART_NODE': {n.partition: n.name for n in order},
        'NODE_CPUS': {n.name: n.cpus for n in ns},
        'MOUNTS': {n.name: n.data_mount for n in ns},
        'DISKS': {n.name: (n.hw['gpus'], n.data_mount) for n in ns},
        'NODE_GPU_COUNT': {n.name: n.hw['gpus'] for n in ns},
        'NODE_SHARDS': {n.name: n.shards for n in order},
        'OPS_MAP': {n.name: n.operator for n in ns},
        'NODE_META': {n.name: n.resources() for n in order},
        'HARDWARE': {
            n.name: (n.hw['vram_gib'], n.hw['compute'], n.partition, n.cpus, n.hw['request_limit_gib'])
            for n in order
        },
    }
    return {k: repr(v) for k, v in maps.items()}
