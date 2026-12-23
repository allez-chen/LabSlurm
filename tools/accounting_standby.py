"""Operator-only MariaDB planned switchover. Never invoked by install, boot or health checks.

For a planned cutover only. Both slurmdbd writers must be stopped. An unreachable
primary is NOT proof of fencing. Never resets replication, deletes data or starts
services. The old primary must stay fenced until it has been rebuilt as a replica.
"""
import argparse
import json
import os
import re
import subprocess
from pathlib import Path


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def sql(q):
    return subprocess.check_output(
        ['mariadb', '--no-defaults', '--protocol=socket', '-BN', '-e', q],
        text=True, timeout=8).strip()


def server():
    host, sid, ro, log, relay, gtid, strict, fmt = sql(
        "SELECT @@hostname,@@server_id,@@read_only,@@log_bin,@@log_slave_updates,"
        "IFNULL(NULLIF(@@gtid_current_pos,''),'-'),@@gtid_strict_mode,@@binlog_format"
    ).split('\t')
    return dict(host=host, server_id=int(sid), read_only=int(ro), binlog=int(log),
                relay=int(relay), position=gtid, strict=int(strict), format=fmt)


def replica():
    lines = sql('SHOW ALL SLAVES STATUS\\G').splitlines()
    require(sum('Slave_IO_Running:' in s for s in lines) == 1, 'need exactly one replication channel')
    return {k.strip():v.strip() for k,sep,v in (s.partition(':') for s in lines) if sep}


def ready(source, target, status):
    for row in (source, target):
        require(row['binlog'] and row['strict'] and row['relay'] and row['format']=='ROW'
                and row['read_only'] and row['server_id'] > 0, 'replication settings or fencing')
    require(source['server_id'] != target['server_id'] and
            int(status['Master_Server_Id']) == source['server_id'], 'source identity mismatch')
    require(status['Slave_IO_Running']=='Yes' and status['Slave_SQL_Running']=='Yes'
            and status['Last_IO_Errno']=='0' and status['Last_SQL_Errno']=='0'
            and status['Seconds_Behind_Master']=='0' and status['Using_Gtid']=='Slave_Pos'
            and status['Master_SSL_Allowed']=='Yes' and status['Master_SSL_Verify_Server_Cert']=='Yes',
            'replica not ready or unverified transport')
    require(source['position'] == target['position'] and re.fullmatch(
        r'\d+-\d+-\d+(?:,\d+-\d+-\d+)*',source['position']), 'GTID mismatch')


def stopped():
    require(sql("SELECT COUNT(*) FROM information_schema.innodb_trx") == '0', 'pending transactions')
    require(subprocess.check_output(['systemctl','show','slurmdbd','-p','ActiveState','--value'],
                                    text=True).strip()=='inactive', 'stop local slurmdbd first')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['inspect','fence','promote'])
    parser.add_argument('--source', type=Path)
    parser.add_argument('--confirm-host')
    parser.add_argument('--maintenance',action='store_true')
    args = parser.parse_args()
    current = server()
    if args.action=='inspect':
        print(json.dumps(current))
        return
    require(os.geteuid()==0 and args.maintenance and args.confirm_host==current['host'],
            'manual maintenance confirmation required')
    stopped()
    if args.action=='fence':
        require(not sql('SHOW ALL SLAVES STATUS') and current['binlog'] and current['strict']
                and current['relay'] and current['format']=='ROW', 'not a configured primary')
        sql('SET GLOBAL read_only=ON')
        stopped()
        print(json.dumps(server()))
        return
    require(args.source is not None, 'supply freshly transferred fence receipt')
    source = json.loads(args.source.read_text())
    ready(source, current, replica())
    # Confirm out of band that no privileged writers can bypass read_only.
    require(input('Old primary isolated from writers and restart blocked? Type its hostname: ')
            == source['host'], 'fence confirmation required')
    stopped()
    ready(source, server(), replica())
    sql('STOP SLAVE')
    require(server()['position']==source['position'], 'position changed, keep fenced and reconcile')
    sql('SET GLOBAL read_only=OFF')
    print('Promoted. Keep old primary fenced. Configure the sole slurmdbd writer before starting it.')


if __name__ == '__main__':
    main()
