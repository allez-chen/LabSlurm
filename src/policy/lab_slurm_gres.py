#!/usr/bin/env python3
"""Single authoritative Slurm GRES allocation reader (`scontrol show job -d`).
Shared by lab-legacy-gpu-guard.py, lab-submit, and Web server.py so monitoring,
scheduling, and hold-protection always share the exact same deployment source.
"""
import json, re, subprocess
import lab_hold

SLURM_BIN_DEFAULT = "/opt/lab-slurm/25.11.9/bin"
_ACTIVE_STATES = frozenset(("RUNNING", "COMPLETING", "STOPPED", "SUSPENDED", "CONFIGURING"))
_CPU_TAG = re.compile(
    r'LAB_OWNER=[a-zA-Z0-9._-]+;LAB_TARGET=[a-zA-Z0-9._-]+;LAB_MODE=(?:pin|auto);'
    r'LAB_CPU_ONLY=1;LAB_MPS=0;LAB_AUTO=1;LAB_KEY=[0-9a-f]{32};(?:LAB_RAM=E[12];)?'
)


def cpu_only(uid, gres, tag):
    """Require the broker identity, exact CPU mode and Slurm's empty %b."""
    return (str(uid) == lab_hold.DISPATCH and gres in ('N/A', '(null)', '')
            and bool(_CPU_TAG.fullmatch(tag or '')))

_RE_JOB_SPLIT = re.compile(r"\n(?=JobId=)")
_RE_JOB_ID = re.compile(r"\bJobId=(\d+)")
_RE_JOB_STATE = re.compile(r"\bJobState=(\S+)")
_RE_JOB_NAME = re.compile(r"\bJobName=(\S+)")
_RE_USER_ID = re.compile(r"\bUserId=([^\s(]+)\((\d+)\)")
_RE_COMMENT = re.compile(r"\bComment=([^\n]+)")
_RE_LAB_OWNER = re.compile(r"LAB_OWNER=([^;,\s]+)")
_RE_NODES_GRES = re.compile(r"^\s+Nodes=(\S+)\s+.*?GRES=(\S+)", re.M)
_RE_WHOLE_GPU = re.compile(r"gpu(?::[^:(,]+)?:\d+\(IDX:([^)]+)\)")
_RE_SHARD_GRES = re.compile(r"shard(?::[^:(,]+)?:\d+\(([^)]+)\)")
_RE_SHARD_FRAC = re.compile(r"(\d+)/(\d+)")


def _expand_idx_spec(spec):
    out = []
    for tok in (spec or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        if "-" in tok:
            a, b = tok.split("-", 1)
            if a.isdigit() and b.isdigit():
                out.extend(range(int(a), int(b) + 1))
        elif tok.isdigit():
            out.append(int(tok))
    return out


def _empty_slot():
    return {"exclusive": False, "used_shards": 0, "hold_jids": [], "user_jobs": []}


def query_slurm_gres_allocations(slurm_bin=SLURM_BIN_DEFAULT, timeout=5):
    """Return {(node, slurm_idx): {'exclusive': bool, 'used_shards': int, 'hold_jids': [...], 'user_jobs': [...]}}."""
    try:
        out = subprocess.check_output(
            [f"{slurm_bin}/scontrol", "show", "job", "-d"],
            text=True,
            timeout=timeout,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return {}
    if not out:
        return {}

    alloc = {}
    for blk in _RE_JOB_SPLIT.split(out):
        # Filter out COMPLETED/CANCELLED/PENDING blocks immediately before running 5+ extra regexes.
        m_st = _RE_JOB_STATE.search(blk)
        if not m_st or m_st.group(1).upper() not in _ACTIVE_STATES:
            continue
        m_id = _RE_JOB_ID.search(blk)
        if not m_id:
            continue
        jid = m_id.group(1)
        m_name = _RE_JOB_NAME.search(blk)
        jname = m_name.group(1) if m_name else ""
        m_user = _RE_USER_ID.search(blk)
        owner = m_user.group(1) if m_user else "?"
        m_com = _RE_COMMENT.search(blk)
        if m_com:
            m_own = _RE_LAB_OWNER.search(m_com.group(1))
            if m_own:
                owner = m_own.group(1)
        uid = m_user[2] if m_user else ''
        comment = m_com[1].strip() if m_com else ''
        acct = re.search(r'\bAccount=(\S+)', blk)

        for m_line in _RE_NODES_GRES.finditer(blk):
            node = m_line.group(1)
            gres_s = m_line.group(2)
            is_hold = bool(acct and lab_hold.verified(jname, uid, node, comment, acct[1]))

            # Whole GPU: gpu[:type]:N(IDX:0) or (IDX:0-1,3)
            if "gpu" in gres_s:
                for m_gpu in _RE_WHOLE_GPU.finditer(gres_s):
                    for sidx in _expand_idx_spec(m_gpu.group(1)):
                        slot = alloc.get((node, sidx))
                        if slot is None:
                            slot = _empty_slot()
                            alloc[(node, sidx)] = slot
                        slot["exclusive"] = True
                        if is_hold:
                            if jid not in slot["hold_jids"]:
                                slot["hold_jids"].append(jid)
                        else:
                            slot["user_jobs"].append(
                                {
                                    "id": jid,
                                    "name": jname,
                                    "user": owner,
                                    "exclusive": True,
                                    "shards": 0,
                                }
                            )

            # Shard: shard[:type]:N(0/4,1/4,0/4,0/4)
            if "shard" in gres_s:
                for m_sh in _RE_SHARD_GRES.finditer(gres_s):
                    for sidx, frac in enumerate(m_sh.group(1).split(",")):
                        m_f = _RE_SHARD_FRAC.match(frac.strip())
                        if not m_f:
                            continue
                        used_k = int(m_f.group(1))
                        if used_k <= 0:
                            continue
                        slot = alloc.get((node, sidx))
                        if slot is None:
                            slot = _empty_slot()
                            alloc[(node, sidx)] = slot
                        slot["used_shards"] += used_k
                        if used_k == int(m_f.group(2)):
                            slot["full_width"] = True
                        if is_hold:
                            if jid not in slot["hold_jids"]:
                                slot["hold_jids"].append(jid)
                        else:
                            slot["user_jobs"].append(
                                {
                                    "id": jid,
                                    "name": jname,
                                    "user": owner,
                                    "exclusive": False,
                                    "shards": used_k,
                                }
                            )
    return alloc


if __name__ == "__main__":
    a = query_slurm_gres_allocations()
    for (n, idx), v in sorted(a.items()):
        print(f"{n} IDX:{idx} -> {json.dumps(v, ensure_ascii=False)}")
