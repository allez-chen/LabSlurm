"""Shared dashboard/queue filtering. Never changes actual Slurm priority."""

import fcntl
import hmac
import html
import json
import os
from pathlib import Path
import re
import tempfile
import time

import lab_notice_state as state

ROOT = Path("/var/lib/lab-slurm-notices")
MODES = {"all", "mine"}
PUBLIC_RECENT = 20
_ORDER = {"ST": 0, "S": 1, "CG": 2, "R": 3, "CF": 4, "PD": 5}


def _sort_key(job):
    pending = job["state"] == "PD"
    number = str(job["id"])
    return (
        _ORDER.get(job["state"], 6),
        -int(job.get("priority") or 0) if pending else 0,
        (job.get("submitted") or "~") if pending else "",
        int(number) if number.isdigit() else 0,
        number,
    )


def queue(jobs, aliases):
    """Order once, derive global pending positions before filtering by owner."""
    ordered = sorted((j for j in jobs if not j["name"].startswith("legacy-gpu-hold-")), key=_sort_key)
    pending = [j["id"] for j in ordered if j["state"] == "PD"]
    positions = {job: i for i, job in enumerate(pending, 1)}
    if aliases:
        ordered = [j for j in ordered if j["user"] in aliases or j.get("target_user") in aliases]
    return ordered, positions


def position(job, ranks):
    rank = ranks.get(job["id"])
    if not rank:
        return ""
    return (
        '<span class="lab-timing" title="按当前优先级排序，实际派发还取决于资源匹配">'
        f'全队列第 {rank} 位 / 共 {len(ranks)} 个</span>'
    )


def summary(items, positions):
    ranks = [positions[j["id"]] for j in items if j["id"] in positions]
    if not ranks:
        return ""
    label = "排队第" if len(ranks) == 1 else "最靠前的任务排第"
    return f" · {label} {min(ranks)} 位（共 {len(positions)} 个排队）"


def _valid(data):
    if not isinstance(data, dict):
        return {}
    limit = time.time_ns() + 60 * 10**9
    return {
        k: v
        for k, v in data.items()
        if isinstance(k, str)
        and re.fullmatch(r"[0-9a-f]{64}", k)
        and isinstance(v, list)
        and len(v) == 2
        and type(v[0]) is int
        and 0 < v[0] < limit
        and isinstance(v[1], str)
        and v[1] in MODES
    }


def snapshot():
    try:
        return _valid(json.loads((ROOT / "views.json").read_bytes()))
    except (FileNotFoundError, OSError, ValueError):
        return {}


def _merge(data):
    if not data:
        return
    ROOT.mkdir(mode=0o700, exist_ok=True)
    if ROOT.is_symlink() or ROOT.stat().st_uid != os.geteuid() or ROOT.stat().st_mode & 0o077:
        raise PermissionError("unsafe preference directory")
    with (ROOT / "views.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = snapshot()
        changes = {k: v for k, v in data.items() if v > current.get(k, [0, ""])}
        if not changes:
            return
        current.update(changes)
        with tempfile.NamedTemporaryFile(dir=ROOT, delete=False) as new:
            new.write(json.dumps(current, separators=(",", ":")).encode())
            new.flush()
            os.fsync(new.fileno())
        os.replace(new.name, ROOT / "views.json")
        fd = os.open(ROOT, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def sync(data):
    """HA preference replication must never interrupt controller synchronization."""
    try:
        _merge(_valid(data))
    except (OSError, ValueError) as exc:
        print("View preferences unavailable", type(exc).__name__, flush=True)


def save(sess, form, api):
    scope = state.owner(sess, api)
    if (
        not scope
        or not sess.get("csrf")
        or not hmac.compare_digest(sess["csrf"].encode(), form.get("csrf", "").encode())
    ):
        return 403
    mode = form.get("view")
    if mode not in MODES or form.get("page") not in ("/", "/jobs"):
        return 400
    _merge({scope: [time.time_ns(), mode]})
    return 200


def mine(sess, qs, api):
    # Direct deep links never overwrite the stored preference.
    flag = qs.get("mine", [""])[0]
    if flag in ("1", "0"):
        return flag == "1"
    if qs.get("user") or not sess or not sess.get("is_personal"):
        return False
    scope = state.owner(sess, api)
    return snapshot().get(scope, [0, "all"])[1] == "mine"


def switch(page, sess, selected, mine_mode, label):
    public_label = "全集群队列" if page == "/jobs" else "全集群视图"
    public_class = "seg-btn" if selected else "seg-btn active"
    mine_class = "seg-btn active" if mine_mode else "seg-btn"
    if not sess or not sess.get("is_personal"):
        return (
            f'<div class="seg-ctrl"><a class="{public_class}" href="{page}">{public_label}</a>'
            f'<a class="{mine_class}" href="{page}?mine=1">仅看我的任务</a></div>'
        )
    csrf = html.escape(sess["csrf"])
    title = html.escape(label(sess["primary_user"]))
    return f"""<form class="seg-ctrl" method="post" action="/account/queue-view">
      <input type="hidden" name="csrf" value="{csrf}">
      <input type="hidden" name="page" value="{page}">
      <button class="{public_class}" name="view" type="submit" value="all">{public_label}</button>
      <button class="{mine_class}" name="view" type="submit" value="mine">仅看我的任务 ({title})</button>
    </form>"""
