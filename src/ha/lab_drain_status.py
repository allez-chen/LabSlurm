"""Read-only reboot-drain evidence. Never authorize an outage from a sample."""

import datetime
import re
import subprocess
import time

import lab_storage_view as storage

SQUEUE = "/opt/lab-slurm/25.11.9/bin/squeue"
NODES = frozenset(storage.NODES.values())
HOLD_NAMES = {"legacy-gpu-hold-" + site for site in NODES}
JOB = re.compile(r"[1-9][0-9]{0,9}(?:_[0-9]{1,10})?(?:\+[0-9]{1,4})?")
NOTE = (
    "仅供人工核查，不能据此判定可以重启。提交机不一定是存储机。"
    "跨机引用只反映最近 45 秒内的采样，未覆盖未来读写。"
    "排队作业尚无运行采样，存量保护占位也无法反映其实际进程的依赖。"
)


def _queue():
    # JobName is needed only to recognize the four system placeholders.
    # It is discarded at parse time. Never request commands, paths or comments.
    result = subprocess.run(
        [SQUEUE, "-a", "-h", "-o", "%i|%t|%N|%S|%j"],
        timeout=6,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        encoding="utf-8",
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C.UTF-8"},
    )
    return result.stdout.splitlines()


def _parse(lines, out):
    jobs = {}
    for line in lines:
        if not line.strip():
            continue
        parts = line.split("|", 4)
        if len(parts) != 5 or not JOB.fullmatch(parts[0]):
            out["queue"] = "partial"
            continue
        jid, state, node, start, name = parts
        if state not in storage.ACTIVE and state != "PD":
            out["queue"] = "partial"
            out["unknown_storage"][jid] = "unsupported_state"
            continue
        if name in HOLD_NAMES:
            out["legacy_holds"].append(jid)
            continue
        if jid in jobs:
            out["queue"] = "partial"
            jobs[jid]["node"] = None
            continue
        jobs[jid] = {
            "id": jid,
            "state": state,
            "node": node if node in NODES and state != "PD" else None,
            "started": start,
            "name": "",
        }
    return list(jobs.values())


def _sample(job, report, target, out, now):
    jid, site = job["id"], job["node"]
    if site == target:
        out["running_here"].append(jid)
        return
    if site is None:
        out["unknown_storage"][jid] = "execution_node_unknown"
        return
    try:
        stamp, refs, partial = report
        started = datetime.datetime.fromisoformat(job["started"]).timestamp()
        if not (started <= stamp and -3 <= now - stamp <= 45):
            raise ValueError("expired")
        if not isinstance(refs, dict) or type(partial) is not bool:
            raise ValueError("invalid")
    except (TypeError, ValueError, OverflowError, OSError):
        out["unknown_storage"][jid] = "missing_or_stale"
        return
    if partial:
        out["unknown_storage"][jid] = "partial"
    if refs.get(target):
        out["remote_refs"].append(
            {"id": jid, "node": site, "sample": "partial" if partial else "observed",
             "roles": [storage.LABELS[k] for k in refs[target] if k in storage.LABELS]}
        )
    elif not partial:
        out["sampled_without_match"].append(jid)


def summary(node, lines=None, *, origins=True):
    """Use the active controller's signed origins and preexisting storage telemetry."""
    if node not in NODES:
        raise ValueError("unknown Slurm node")
    out = {
        "node": node,
        "advisory_only": True,
        "queue": "ok",
        "submitted": {"active": [], "pending": []},
        "running_here": [],
        "remote_refs": [],
        "sampled_without_match": [],
        "unknown_origin": [],
        "unknown_storage": {},
        "legacy_holds": [],
        "note": NOTE,
    }
    try:
        jobs = _parse(_queue() if lines is None else lines, out)
    except (subprocess.SubprocessError, OSError, UnicodeError):
        out["queue"] = "unavailable"
        return out
    external = [j for j in jobs if j["node"] and j["node"] != node]
    try:
        reports = storage.reports(external) if external else {}
        if not isinstance(reports, dict):
            reports = {}
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
        reports = {}
    now = time.time()
    for job in jobs:
        jid = job["id"]
        origin = storage.origin(jid) if origins and jid.isdigit() else ""
        pending = job["state"] == "PD"
        if origin == node:
            out["submitted"]["pending" if pending else "active"].append(jid)
        elif origin not in NODES:
            out["unknown_origin"].append(jid)
        if pending:
            out["unknown_storage"][jid] = "pending"
        else:
            _sample(job, reports.get(jid), node, out, now)
    return out


def warning(report):
    if report['queue'] == 'unavailable':
        return '无法核实队列，请勿据此重启。'
    refs = report['remote_refs']
    details = '、'.join('#' + x['id'] + ' ' + x['node'] + '（' + '/'.join(x['roles']) + '）'
                       for x in refs)
    pending = sum(v == 'pending' for v in report['unknown_storage'].values())
    uncertain = len(report['unknown_storage']) - pending
    prefix = '队列不完整 · ' if report['queue'] != 'ok' else ''
    return (prefix + f"本机运行 {len(report['running_here'])}，外机引用 {len(refs)}，"
            f"采样待核实 {uncertain}，排队未采样 {pending}，存量占位 {len(report['legacy_holds'])}。"
            + (details + '。重启可能中断外机读写。' if details else '未观察到引用不代表可以重启。'))


def warnings(nodes):
    try:
        lines = _queue()
        return {node: warning(summary(node, lines, origins=False)) for node in nodes}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return {node: '未能核实存储依赖，请勿据此重启。' for node in nodes}
