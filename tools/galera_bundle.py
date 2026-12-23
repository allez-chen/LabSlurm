"""Render isolated, opt-in accounting HA configuration. No live installation."""

import argparse
from pathlib import Path
import shutil
import lab

TLS = "/etc/lab-accounting"
LOOP = "127.0.0.1"


def proxy(a, b):
    return f"""global
    external-check
    nbthread 1
    insecure-fork-wanted
    maxconn 512
defaults
    mode tcp
    timeout connect 3s
    timeout client 1h
    timeout server 1h
    timeout check 3s
listen lab_accounting
    bind {LOOP}:13306
    option external-check
    external-check path /usr/bin:/bin
    external-check command {TLS}/galera_check.py
    default-server inter 3s fall 2 rise 3 on-marked-down shutdown-sessions
    server head {a}:3306 check
    server standby {b}:3306 check backup
"""


def generate(nodes, dest):
    nodes = {node.slot: node for node in nodes}
    head, backup, witness = [nodes[k] for k in ("head", "standby", "worker")]
    endpoints = f"gcomm://{head.ip},{backup.ip}"
    opts = (
        f"socket.ssl=yes;socket.ssl_ca={TLS}/ca.pem;socket.ssl_cert={TLS}/galera.pem;"
        f"socket.ssl_key={TLS}/galera.key;pc.ignore_quorum=false;pc.ignore_sb=false"
    )
    dest.mkdir(mode=0o700, exist_ok=False)
    for sid, node in enumerate((head, backup), 1):
        folder = dest / node.slot
        folder.mkdir()
        (folder / "galera.cnf").write_text(
            f"""[mariadb]
bind-address={node.ip}
server_id={sid}
binlog_format=ROW
default_storage_engine=InnoDB
innodb_autoinc_lock_mode=2
innodb_flush_log_at_trx_commit=1
wsrep_on=ON
wsrep_provider=/usr/lib/galera/libgalera_smm.so
wsrep_cluster_name=lab-accounting
wsrep_cluster_address={endpoints}
wsrep_node_name={node.hostname}
wsrep_node_address={node.ip}
wsrep_sst_method=mariabackup
wsrep_provider_options="{opts};gcache.size=512M;gcache.recover=yes;gmcast.listen_addr=tcp://{node.ip}:4567"
ssl_ca={TLS}/ca.pem
ssl_cert={TLS}/db.pem
ssl_key={TLS}/db.key
require_secure_transport=ON
[sst]
encrypt=4
ssl-ca={TLS}/ca.pem
ssl-cert={TLS}/galera.pem
ssl-key={TLS}/galera.key
"""
        )
        (folder / "haproxy.cfg").write_text(proxy(head.ip, backup.ip))
        shutil.copyfile(Path(__file__).with_name("galera_check.py"), folder / "galera_check.py")
        (folder / "galera_check.py").chmod(0o755)
        (folder / "lab-db-route.service").write_text(
            f"""[Unit]
Description=Local quorum-aware accounting endpoint
After=network-online.target
Before=slurmdbd.service
[Service]
User=haproxy
Group=haproxy
ExecStart=/usr/sbin/haproxy -db -f {TLS}/haproxy.cfg
Restart=on-failure
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
[Install]
WantedBy=multi-user.target
"""
        )
        (folder / "slurmdbd-ha.conf").write_text(
            """[Unit]
Wants=lab-db-route.service
After=lab-db-route.service
[Service]
Restart=on-failure
RestartSec=15
"""
        )
        (folder / "probe.cnf.example").write_text(
            f"""[client]
user=lab_probe
ssl-ca={TLS}/ca.pem
ssl-cert={TLS}/probe.pem
ssl-key={TLS}/probe.key
ssl-verify-server-cert
"""
        )
    (dest / "worker").mkdir()
    (dest / "worker" / "garbd.cfg").write_text(
        f"""group=lab-accounting
name=lab-witness
address={endpoints}
options={opts};gmcast.listen_addr=tcp://{witness.ip}:4567
"""
    )
    (dest / "worker" / "lab-db-witness.service").write_text(
        f"""[Unit]
Description=Galera quorum witness
After=network-online.target
[Service]
User=garb
ExecStart=/usr/bin/garbd --cfg {TLS}/garbd.cfg
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
StateDirectory=lab-garbd
WorkingDirectory=/var/lib/lab-garbd
[Install]
WantedBy=multi-user.target
"""
    )
    (dest / "slurm.conf.merge").write_text(
        f"""AccountingStorageHost={head.ip}
AccountingStorageBackupHost={backup.ip}
"""
    )
    (dest / "slurmdbd.conf.merge").write_text(
        f"""DbdHost={head.hostname}
DbdAddr={head.ip}
DbdBackupHost={backup.hostname}
StorageHost={LOOP}
StoragePort=13306
StorageParameters=SSL_CA={TLS}/ca.pem,SSL_CERT={TLS}/dbd.pem,SSL_KEY={TLS}/dbd.key
"""
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--site", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    generate(lab.site_config(args.site)[0], lab.external(args.out))
