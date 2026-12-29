"""Derive node-specific outputs from a validated inventory, without probing hardware."""

from pprint import pformat

GLOBAL_PRICE = {'cpu': 8.0, 'mem': 2.3, 'gpu': 112.0, 'shard': 8.5}


def weights(price):
    return f'CPU={price["cpu"]},Mem={price["mem"]}G,GRES/gpu={price["gpu"]},GRES/shard={price["shard"]}'


def device(node):
    count = node.hw['gpus']
    return '/dev/nvidia0' if count == 1 else f'/dev/nvidia[0-{count-1}]'


def slurm_config(order):
    """One exact partition per host. This is required for charging jobs at the host rate."""
    standby, head, *_ = order
    servers = []
    gres = []
    partitions = []
    for n in order:
        h = n.hw
        alias = f' NodeHostname={n.hostname}' if n.hostname != n.name else ''
        gpu = h['gpus']
        shards = gpu * n.shards
        suffix = ' Parameters=allow_ecores' if h.get('allow_ecores') else ''
        if n.hardware_cpus > n.cpus:
            last = n.hardware_cpus - 1
            suffix += f' CpuSpecList={n.cpus}' + (f'-{last}' if last != n.cpus else '')
        servers.append(
            f'NodeName={n.name}{alias} NodeAddr={n.ip} CPUs={n.hardware_cpus} Boards=1 '
            f'SocketsPerBoard={h["sockets"]} CoresPerSocket={h["cores_per_socket"]} '
            f'ThreadsPerCore={h["threads_per_core"]} RealMemory={h["memory_mib"]} '
            f'Gres=gpu:{h["gres_type"]}:{gpu},shard:{shards} '
            f'Feature={n.profile},{h["arch"]},mem{h["vram_gib"]}g State=UNKNOWN Weight={h["weight"]}{suffix}'
        )
        gres.extend(
            [
                f'NodeName={n.name} Name=gpu Type={h["gres_type"]} File={device(n)}',
                f'NodeName={n.name} Name=shard Count={shards} File={device(n)}',
            ]
        )
    sources = ','.join(dict.fromkeys((head.name, *standby.aliases)))

    def part(name, nodes, price, default=''):
        return (
            f'PartitionName={name} Nodes={nodes} {default}AllocNodes={sources} MaxTime=7-00:00:00 '
            f'State=UP OverSubscribe=NO TRESBillingWeights="{weights(price)}"'
        )

    partitions.append(part('gpu-all', ','.join(n.name for n in order), GLOBAL_PRICE, 'Default=YES '))
    partitions.extend(part(n.partition, n.name, n.hw['billing']) for n in order)
    return {
        'EDGE_PARTITION_LINE': part(order[3].partition, order[3].name, order[3].hw['billing']),
        'GLOBAL_SHARD_PRICE': str(GLOBAL_PRICE['shard']),
        'SLURM_NODES': '\n'.join(servers),
        'SLURM_PARTITIONS': '\n'.join(partitions),
        'GRES_LINES': '\n'.join(gres),
    }


def native(order):
    """One MPS wire order for Python and shell, independent of inventory JSON order."""
    cases = []
    rows = []
    hosts = []
    for i, n in enumerate(order):
        size = n.hw['vram_gib']
        aliases = '|'.join(n.aliases)
        cases.append(f'  {aliases}) node={n.name}; slot={i}; total={n.shards} ;;')
        rows.append('    {"%s", %d, %d},' % (n.name, size, n.hw['placement_compute']))
        for alias in n.aliases:
            hosts.append('    {"%s", "%s", "%s"},' % (alias, n.name, n.user_root))
    return dict(MPS_CASES='\n'.join(cases), C_HARDWARE='\n'.join(rows), C_HOSTS='\n'.join(hosts))


def outputs(ns):
    head, standby, worker, edge, *extra = ns
    order = [standby, head, worker, edge, *extra]
    prices = {'gpu-all': GLOBAL_PRICE, **{n.partition: n.hw['billing'] for n in order}}
    legacy = {
        n.name: dict(
            eff_compute=float(n.hw['placement_compute']),
            shards_per_gpu=n.shards,
            max_cpus=n.cpus,
            max_mem_gb=n.hw['request_limit_gib'],
            tie=i * 2,
        )
        for i, n in enumerate((head, edge, standby, worker, *extra))
    }
    config = slurm_config(order)
    config.update(native(order))
    config.update(
        NODE_COUNT=str(len(ns)),
        GPU_COUNT=str(sum(n.hw['gpus'] for n in ns)),
        PARTITIONS=','.join(n.partition for n in ns),
        PART_NODES=repr({n.partition: [n.name] for n in ns}),
        WEIGHTS=pformat(prices, sort_dicts=False),
        LEGACY_HW=pformat(legacy, sort_dicts=False),
        PER_USER_NODES=repr(tuple(n.name for n in ns if n.data_mount != n.user_root)),
        NO_POOL_NODES=repr(tuple(n.name for n in extra + [edge])),
        NODE_MODELS=repr(tuple(n.hw['gpu_model'] for n in ns)),
        NODE_LABELS=repr(
            {
                n.name: ('主控机 · ' if n.slot == 'head' else '')
                + str(n.hw['gpus'])
                + '×'
                + n.hw['gpu_model']
                for n in ns
            }
        ),
        LOGIN_OPTIONS=repr(tuple((n.name, f'{n.name} · {n.hw["gpu_model"]}') for n in ns)),
        ENDPOINT_NAMES=', '.join(n.name for n in ns),
        ENDPOINT_IPS=', '.join(n.ip for n in ns),
        GUIDE_NODES=', '.join(f'{n.name}={n.ip}' for n in ns),
        PEERS=' '.join(dict.fromkeys([n.ip for n in ns] + [a for n in ns for a in n.aliases])),
        SHARD_MAP=repr(
            {
                n.name: dict(
                    gpus=n.hw['gpus'],
                    type=n.hw['gres_type'],
                    shards=n.shards * n.hw['gpus'],
                    partition=n.partition,
                    shard_w=str(n.hw['billing']['shard']),
                    devs=device(n),
                )
                for n in order
            }
        ),
    )
    return config


def billing_row(n):
    from decimal import Decimal, ROUND_HALF_UP

    h = n.hw
    p = h["billing"]
    size = h["vram_gib"]
    per_gib = (Decimal(str(p["gpu"])) / size).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return (
        f'<tr><td><span class="tag-mono">{n.partition}</span> <span class="panel-meta">{n.name} · {size}G</span></td>'
        f'<td class="text-right mono num"><strong>{p["gpu"]}</strong></td>'
        f'<td class="text-right mono num">{p["shard"]} <span class="panel-meta">({n.shards}片)</span></td>'
        f'<td class="text-right mono num">{per_gib}</td><td class="text-right mono num">{p["cpu"]}</td>'
        f'<td class="text-right mono num">{p["mem"]}</td><td style="color:var(--text-secondary)">'
        f'1 卡 ≈ {n.cpus/h["gpus"]:g} 核 ≈ {h["request_limit_gib"]/h["gpus"]:g} GiB RAM</td></tr>'
    )


def dashboard(ns):
    summaries = {n.name: f'{n.hw["gpus"]}×{n.hw["gpu_model"]} · {n.ip}' for n in ns}
    return dict(
        GPU_WEIGHTS=repr({n.name: n.hw['billing']['gpu'] / 100 for n in ns}),
        SHARD_WEIGHTS=repr({n.name: n.hw['billing']['shard'] / 100 for n in ns}),
        DISK_MEDIA=repr(
            {n.name: ('NVMe SSD', 'NVMe SSD' if n.role == 'edge' else 'SATA HDD') for n in ns}
        ),
        NODE_SUMMARIES=repr(summaries),
        BILLING_ROWS='\n'.join(billing_row(n) for n in ns),
        GUIDE_HARDWARE='，'.join(
            f'`{n.name}` {n.hw["gpus"]} × {n.hw["vram_gib"]} GiB · {n.ip}' for n in ns
        )
        + '。',
    )
