#!/usr/bin/env bash
# Manage one _labmps nvidia-cuda-mps-control daemon per physical GPU on this host.
# Actions: start | ensure | check | status | stop
set -euo pipefail

ACTION="${1:-start}"

mps_alive() {
  local pipe="$1"
  [[ -S "$pipe/control" ]] || return 1
  echo get_server_list | CUDA_MPS_PIPE_DIRECTORY="$pipe" timeout 3 nvidia-cuda-mps-control >/dev/null 2>&1
}

mps_servers() {
  local pipe="$1"
  echo get_server_list | CUDA_MPS_PIPE_DIRECTORY="$pipe" timeout 3 nvidia-cuda-mps-control 2>/dev/null | tr '\n' ' ' | xargs echo
}

# A busy controller can time out while it still owns its socket. Only
# discard stale endpoints when the kernel has no corresponding binding.
endpoints_free() {
  local pipe="$1"
  [[ -r /proc/net/unix ]] || return 1
  awk -v root="$pipe/" '
    $8 == root "control" || $8 == root "control_privileged" { live=1 }
    END { exit (NR < 1 || live) }
  ' /proc/net/unix
}

ensure_gpu() {
  local idx="$1" uuid="$2" short="$3" pipe="$4" log="$5" lock="$6"
  for target in "$pipe" "$log" "$lock"; do
    [[ ! -L "$target" && ( ! -e "$target" || -O "$target" ) ]] || return 1
  done
  mkdir -p "$pipe" "$log" || return 1
  [[ -O "$pipe" && -O "$log" && ! -L "$pipe" && ! -L "$log" ]] || return 1
  chmod 755 "$pipe" "$log" || return 1

  (
    flock -x -w 10 9 || {
      echo "[lab-mps-daemons] ERROR: lock timeout on $lock for GPU $idx ($short)" >&2
      exit 1
    }

    if mps_alive "$pipe"; then
      exit 0
    fi

    if ! endpoints_free "$pipe"; then
      echo "[lab-mps-daemons] GPU $idx ($short) controller state uncertain; leaving endpoints intact." >&2
      exit 1
    fi

    echo "[lab-mps-daemons] Starting/recovering MPS control daemon on GPU $idx ($uuid) at $pipe" >&2
    rm -f "$pipe/control" "$pipe/control_privileged" "$pipe/control_lock" "$pipe/shm" || exit 1

    CUDA_DEVICE_ORDER=PCI_BUS_ID \
    CUDA_VISIBLE_DEVICES="$uuid" \
    CUDA_MPS_PIPE_DIRECTORY="$pipe" \
    CUDA_MPS_LOG_DIRECTORY="$log" \
      nvidia-cuda-mps-control -d 9>&- || exit 1

    for _ in $(seq 1 15); do
      if mps_alive "$pipe"; then
        exit 0
      fi
      sleep 0.1
    done

    echo "[lab-mps-daemons] ERROR: GPU $idx ($uuid) MPS control daemon failed post-start get_server_list health check" >&2
    exit 1
  ) 9>"$lock"
}

stop_gpu() {
  local idx="$1" uuid="$2" short="$3" pipe="$4" log="$5" lock="$6"
  (
    flock -x -w 10 9 || {
      echo "[lab-mps-daemons] Stop lock unavailable for GPU $idx ($short)." >&2
      exit 1
    }
    [[ -e "$pipe/control" ]] || exit 0
    if ! mps_alive "$pipe" || ! echo quit | CUDA_MPS_PIPE_DIRECTORY="$pipe" CUDA_MPS_LOG_DIRECTORY="$log" timeout 5 nvidia-cuda-mps-control >/dev/null 2>&1; then
      echo "[lab-mps-daemons] Cannot confirm MPS quit on GPU $idx ($short)." >&2
      exit 1
    fi
    # A failed health check alone cannot confirm an orderly shutdown. The
    # daemon owns its socket and must remove it when it has finished.
    for _ in $(seq 1 20); do
      [[ -e "$pipe/control" ]] || exit 0
      sleep 0.1
    done
    echo "[lab-mps-daemons] MPS socket still present on GPU $idx ($short)." >&2
    exit 1
  ) 9>"$lock"
}

overall_rc=0
gpu_count=0

if ! inventory=$(timeout 8 nvidia-smi --query-gpu=index,uuid --format=csv,noheader); then
  echo "[lab-mps-daemons] GPU inventory unavailable." >&2
  exit 1
fi
while IFS=',' read -r idx uuid; do
  idx=$(echo "$idx" | tr -d '[:space:]')
  uuid=$(echo "$uuid" | tr -d '[:space:]')
  [[ -n "$idx" && -n "$uuid" ]] || continue
  if [[ ! "$idx" =~ ^[0-9]+$ || ! "$uuid" =~ ^GPU-[[:xdigit:]]{8}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{4}-[[:xdigit:]]{12}$ ]]; then
    echo "[lab-mps-daemons] Invalid GPU inventory row." >&2
    overall_rc=1
    continue
  fi
  gpu_count=$((gpu_count + 1))
  short="${uuid#GPU-}"
  short="${short:0:12}"
  pipe="/tmp/mps-shared-${short}"
  log="/tmp/mps-shared-log-${short}"
  lock="/tmp/.lab-mps-ctl-${short}.lock"

  case "$ACTION" in
    start|ensure)
      if ! ensure_gpu "$idx" "$uuid" "$short" "$pipe" "$log" "$lock"; then
        overall_rc=1
      fi
      ;;
    check|status)
      if mps_alive "$pipe"; then
        srvs=$(mps_servers "$pipe" || true)
        echo "GPU ${idx} (${short}): OK (servers: ${srvs:-idle})"
      else
        echo "GPU ${idx} (${short}): DEAD (${pipe})" >&2
        overall_rc=1
      fi
      ;;
    stop)
      stop_gpu "$idx" "$uuid" "$short" "$pipe" "$log" "$lock" || overall_rc=1
      ;;
    *)
      echo "Usage: $0 {start|ensure|check|status|stop}" >&2
      exit 2
      ;;
  esac
done <<<"$inventory"

if (( gpu_count == 0 )); then
  echo "[lab-mps-daemons] ERROR: nvidia-smi returned 0 GPUs" >&2
  exit 1
fi

exit "$overall_rc"
