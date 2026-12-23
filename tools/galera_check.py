#!/usr/bin/python3 -I
"""HAProxy external-check. Never bootstrap, promote or write to a DB."""
import ipaddress
import os
import subprocess
import sys

SQL = """SHOW GLOBAL STATUS WHERE Variable_name IN
('wsrep_cluster_size','wsrep_cluster_status','wsrep_connected','wsrep_ready',
'wsrep_local_state','wsrep_cluster_state_uuid','wsrep_local_state_uuid');
SHOW GLOBAL VARIABLES WHERE Variable_name IN
('wsrep_on','wsrep_desync','wsrep_reject_queries','read_only','wsrep_cluster_name');
SELECT 1 FROM slurm_acct_db.cluster_table LIMIT 1;"""


def ready(output):
    lines = output.splitlines()
    if not lines or lines[-1] != "1":
        return False
    row = dict(s.split("\t", 1) for s in lines[:-1])
    return (
        row["wsrep_cluster_name"] == "lab-accounting"
        and row["wsrep_cluster_status"] == "Primary"
        and row["wsrep_cluster_size"] in ("2", "3")
        and row["wsrep_local_state"] == "4"
        and row["wsrep_local_state_uuid"] == row["wsrep_cluster_state_uuid"]
        and row["wsrep_cluster_state_uuid"].strip("-0")
        and row["wsrep_reject_queries"] == "NONE"
        and all(row[k] == "ON" for k in ("wsrep_connected", "wsrep_ready", "wsrep_on"))
        and all(row[k] == "OFF" for k in ("wsrep_desync", "read_only"))
    )


def main():
    ip = str(ipaddress.IPv4Address(os.environ["HAPROXY_SERVER_ADDR"]))
    if os.environ["HAPROXY_SERVER_PORT"] != "3306":
        return 1
    out = subprocess.check_output(
        [
            "/usr/bin/mariadb",
            "--defaults-file=/etc/lab-accounting/probe.cnf",
            "--protocol=tcp",
            "--connect-timeout=1",
            "--ssl-verify-server-cert",
            "--host",
            ip,
            "-BN",
            "-e",
            SQL,
        ],
        timeout=2,
        text=True,
        stderr=subprocess.DEVNULL,
    )
    return 0 if ready(out) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.exit(1)
