"""Only for cold boot before slurmd. Failure blocks new compute, never controller or NFS."""

import os
from pathlib import Path
import re
import subprocess
import time
import sys

sys.path.insert(0, "/opt/lab-slurm/bin")

import lab_gpu_recorder as gpu

PASS = Path("/run/lab-gpu-boot/passed")
BURN = "/opt/lab-slurm/libexec/lab-gpu-burn"


def idle():
    result = subprocess.run(["/usr/bin/pgrep", "-x", "slurmstepd"], capture_output=True, timeout=3)
    if result.returncode != 1:
        raise RuntimeError("active steps or unknown step state")
    clients = subprocess.check_output(
        ["/usr/bin/nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
        text=True,
        timeout=5,
    )
    if clients.strip():
        raise RuntimeError("existing CUDA clients, refusing GPU load")


def healthy():
    cards, rc = gpu.query()
    if rc or not gpu.full(cards):
        raise RuntimeError("incomplete GPU inventory")
    if any(int(c["temperature.gpu"]) >= 85 for c in cards):
        raise RuntimeError("temperature outside boot check limits")
    return {c["pci.bus_id"].lower()[-12:]: c["uuid"] for c in cards}


def check():
    boot = gpu.boot()
    if PASS.exists() and PASS.read_text() == boot:
        return
    if time.monotonic() > 600:
        raise RuntimeError("late boot check refused; use a scheduled maintenance boot")
    # Wait briefly for cold-device registration before classifying a boot failure.
    for attempt in range(4):
        try:
            before = healthy()
            break
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            if attempt == 3:
                raise
            time.sleep(2)
    idle()
    output = subprocess.check_output(
        [BURN, str(gpu.EXPECTED)],
        timeout=70,
        text=True,
        env={"PATH": "/usr/bin:/bin", "CUDA_DEVICE_ORDER": "PCI_BUS_ID"},
    )
    tested = re.findall(r"^PASS ([a-fA-F0-9:.]+) rounds=[1-9][0-9]*$", output, re.M)
    if len(tested) != len(before) or {p.lower()[-12:] for p in tested} != set(before):
        raise RuntimeError("CUDA devices do not match inventory")
    if healthy() != before:
        raise RuntimeError("device changed during load")
    report = subprocess.run(
        [
            "/usr/bin/journalctl",
            "-b",
            "0",
            "-k",
            "-q",
            "--no-pager",
            "-g",
            "NVRM: Xid|GPU has fallen off the bus|nvidia-modeset: ERROR",
        ],
        capture_output=True,
        text=True,
        timeout=8,
    )
    if report.returncode != 1 or report.stdout.strip() or report.stderr.strip():
        raise RuntimeError("GPU fault or unavailable journal")
    print(output.strip(), flush=True)
    tmp = PASS.with_suffix(".tmp")
    tmp.write_text(boot)
    os.replace(tmp, PASS)


if __name__ == "__main__":
    check()
