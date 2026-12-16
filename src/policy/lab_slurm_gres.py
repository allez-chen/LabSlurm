#!/usr/bin/env python3
"""Single authoritative Slurm GRES allocation reader (`scontrol show job -d`).
Shared by lab-legacy-gpu-guard.py, lab-submit, and Web server.py so monitoring,
scheduling, and hold-protection always share the exact same deployment source.
"""
import json, re, subprocess

SLURM_BIN_DEFAULT = "/opt/lab-slurm/25.11.9/bin"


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
        )
    except Exception:
        return {}

    alloc = {}
    blocks = re.split(r"\n(?=JobId=)", out.strip()) if out.strip() else []
    for blk in blocks:
        m_id = re.search(r"\bJobId=(\d+)", blk)
        m_st = re.search(r"\bJobState=(\S+)", blk)
        if not m_id or not m_st:
            continue
        st = m_st.group(1).upper()
        if st not in ("RUNNING", "COMPLETING", "STOPPED", "SUSPENDED", "CONFIGURING"):
            continue
        jid = m_id.group(1)
        m_name = re.search(r"\bJobName=(\S+)", blk)
        jname = m_name.group(1) if m_name else ""
        m_user = re.search(r"\bUserId=([^\s(]+)\((\d+)\)", blk)
        raw_user = m_user.group(1) if m_user else "?"
        m_com = re.search(r"\bComment=([^\n]+)", blk)
        comment = m_com.group(1).strip() if m_com else ""
        owner = raw_user
        m_own = re.search(r"LAB_OWNER=([^;,\s]+)", comment)
        if m_own:
            owner = m_own.group(1)
        is_hold = jname.startswith("legacy-gpu-hold-")

        for m_line in re.finditer(r"^\s+Nodes=(\S+)\s+.*?GRES=(\S+)", blk, re.M):
            node = m_line.group(1)
            gres_s = m_line.group(2)

            # Whole GPU: gpu[:type]:N(IDX:0) or (IDX:0-1,3)
            for m_gpu in re.finditer(r"gpu(?::[^:(,]+)?:\d+\(IDX:([^)]+)\)", gres_s):
                for sidx in _expand_idx_spec(m_gpu.group(1)):
                    slot = alloc.setdefault((node, sidx), _empty_slot())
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
            for m_sh in re.finditer(r"shard(?::[^:(,]+)?:\d+\(([^)]+)\)", gres_s):
                parts = m_sh.group(1).split(",")
                for sidx, frac in enumerate(parts):
                    m_f = re.match(r"(\d+)/(\d+)", frac.strip())
                    if not m_f:
                        continue
                    used_k = int(m_f.group(1))
                    if used_k <= 0:
                        continue
                    slot = alloc.setdefault((node, sidx), _empty_slot())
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
