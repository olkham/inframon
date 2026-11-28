#!/usr/bin/env python3
"""System metrics reporter for InfraMonitor.

Collects CPU, RAM, GPU, VRAM, and Storage metrics from the host and publishes
them to an MQTT broker at a configurable interval.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt
import psutil

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("node-agent")


def configure_host_procfs() -> str:
    """Point psutil at mounted host /proc when available."""
    if os.name == "nt":
        return "windows"
    host_proc = os.getenv("HOST_PROC", "/host/proc")
    if os.path.isdir(host_proc) and os.path.isfile(os.path.join(host_proc, "stat")):
        psutil.PROCFS_PATH = host_proc
        return host_proc
    return "/proc"


def resolve_node_name() -> str:
    """Resolve a stable, human-readable node name for this host."""
    env_name = os.getenv("NODE_NAME", "").strip()
    if env_name:
        return env_name

    host_hostname_path = Path(os.getenv("HOST_HOSTNAME_FILE", "/host/hostname"))
    if host_hostname_path.is_file():
        name = host_hostname_path.read_text(encoding="utf-8", errors="ignore").strip()
        if name:
            return name

    return socket.gethostname()


def read_load_averages(proc_path: str) -> tuple[float, float, float]:
    """Read 1m, 5m, 15m load averages from procfs or os.getloadavg()."""
    if os.name != "nt":
        loadavg_file = Path(proc_path) / "loadavg"
        if loadavg_file.is_file():
            try:
                parts = loadavg_file.read_text(encoding="utf-8").split()
                return float(parts[0]), float(parts[1]), float(parts[2])
            except (ValueError, IndexError, OSError):
                pass
    # psutil.getloadavg() wraps os.getloadavg() on POSIX and emulates it on Windows
    # (sampled from the processor queue length by a background thread).
    try:
        load_1m, load_5m, load_15m = psutil.getloadavg()
        return float(load_1m), float(load_5m), float(load_15m)
    except (AttributeError, OSError, RuntimeError):
        return 0.0, 0.0, 0.0


def collect_cpu_metrics(proc_path: str) -> dict[str, Any]:
    """Collect CPU utilization percentages, core counts, and load averages."""
    cpu_pct = psutil.cpu_percent(interval=None)
    times_pct = psutil.cpu_times_percent(interval=None)
    load_1m, load_5m, load_15m = read_load_averages(proc_path)

    metrics: dict[str, Any] = {
        "percent": round(float(cpu_pct), 2),
        "user_percent": round(float(getattr(times_pct, "user", 0.0)), 2),
        "system_percent": round(float(getattr(times_pct, "system", 0.0)), 2),
        "count_logical": int(psutil.cpu_count(logical=True) or 0),
        "count_physical": int(psutil.cpu_count(logical=False) or 0),
        "load_1m": round(load_1m, 2),
        "load_5m": round(load_5m, 2),
        "load_15m": round(load_15m, 2),
    }
    # iowait is Linux-only; omit it elsewhere (e.g. Windows) rather than report a fake 0.
    if hasattr(times_pct, "iowait"):
        metrics["iowait_percent"] = round(float(times_pct.iowait), 2)
    return metrics


def collect_ram_metrics() -> dict[str, Any]:
    """Collect RAM and swap usage in bytes and percent."""
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()

    # total - available reflects non-reclaimable usage (Linux) and committed-in-use RAM (Windows).
    used_bytes = max(0, int(mem.total) - int(mem.available))
    ram_percent = round(100.0 * used_bytes / mem.total, 2) if mem.total > 0 else 0.0

    return {
        "used_bytes": used_bytes,
        "total_bytes": int(mem.total),
        "available_bytes": int(mem.available),
        "percent": ram_percent,
        "swap_used_bytes": int(swap.used),
        "swap_total_bytes": int(swap.total),
        "swap_percent": round(float(swap.percent), 2),
    }


EXCLUDED_FSTYPES = {
    "autofs",
    "binfmt_misc",
    "bpf",
    "cgroup",
    "cgroup2",
    "configfs",
    "debugfs",
    "devpts",
    "devtmpfs",
    "efivarfs",
    "fuse.gvfsd-fuse",
    "fuse.lxcfs",
    "fuse.portal",
    "fusectl",
    "hugetlbfs",
    "iso9660",
    "mqueue",
    "nfsd",
    "nsfs",
    "overlay",
    "proc",
    "pstore",
    "ramfs",
    "rpc_pipefs",
    "securityfs",
    "selinuxfs",
    "squashfs",
    "sysfs",
    "systemd-1",
    "tmpfs",
    "tracefs",
}

NETWORK_OR_POOL_FSTYPES = {
    "ceph",
    "cifs",
    "fuse.mergerfs",
    "fuse.rclone",
    "fuse.sshfs",
    "glusterfs",
    "nfs",
    "nfs4",
    "smb3",
    "zfs",
}

EXCLUDED_MOUNT_PREFIXES = (
    "/boot/efi",
    "/dev",
    "/proc",
    "/run",
    "/snap",
    "/sys",
    "/var/lib/containerd",
    "/var/lib/docker",
    "/var/lib/kubelet",
)


def _unescape_proc_mount(text: str) -> str:
    """Decode octal escape sequences used in /proc/mounts (e.g. \\040 -> space)."""
    for oct_seq, ch in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
        text = text.replace(oct_seq, ch)
    return text


def _is_excluded_mount(mountpoint: str) -> bool:
    for prefix in EXCLUDED_MOUNT_PREFIXES:
        if mountpoint == prefix or mountpoint.startswith(prefix + "/"):
            return True
    return False


def _discover_proc_mounts(proc_path: str, rootfs_prefix: str | None) -> list[tuple[str, str, str]]:
    """Discover real storage mounts from /proc/mounts as (container_path, mount_label, device)."""
    mounts_file = Path(proc_path) / "mounts"
    if not mounts_file.is_file():
        return []

    discovered: list[tuple[str, str, str]] = []
    try:
        lines = mounts_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        device = _unescape_proc_mount(parts[0])
        mountpoint = _unescape_proc_mount(parts[1])
        fstype = parts[2]

        if fstype in EXCLUDED_FSTYPES or _is_excluded_mount(mountpoint):
            continue
        if device.startswith("/dev/loop"):
            continue
        if not (device.startswith("/dev/") or fstype in NETWORK_OR_POOL_FSTYPES):
            continue

        if rootfs_prefix:
            container_path = (
                rootfs_prefix
                if mountpoint == "/"
                else os.path.join(rootfs_prefix, mountpoint.lstrip("/"))
            )
        else:
            container_path = mountpoint

        discovered.append((container_path, mountpoint, device))

    # Prefer "/" and shorter mount paths first when deduplicating shared devices (e.g. Btrfs subvolumes).
    discovered.sort(key=lambda item: (len(item[1]), item[1]))
    return discovered


def _stat_path_usage(fs_path: str, display_mount: str, device: str = "") -> dict[str, Any] | None:
    """Return filesystem usage dict for fs_path, or None if unavailable."""
    if hasattr(os, "statvfs"):
        try:
            st = os.statvfs(fs_path)
        except OSError:
            return None

        total = int(st.f_blocks) * int(st.f_frsize)
        if total <= 0:
            return None
        free_avail = int(st.f_bavail) * int(st.f_frsize)
        free_total = int(st.f_bfree) * int(st.f_frsize)
        used = max(0, total - free_total)
        # Match df-style utilization: used / (used + available_to_non_root)
        denom = used + free_avail
        percent = round(100.0 * used / denom, 2) if denom > 0 else 0.0
    else:
        try:
            du = psutil.disk_usage(fs_path)
        except OSError:
            return None
        total = int(du.total)
        if total <= 0:
            return None
        used = int(du.used)
        free_avail = int(du.free)
        percent = round(float(du.percent), 2)

    entry: dict[str, Any] = {
        "mount": display_mount,
        "used_bytes": used,
        "total_bytes": total,
        "free_bytes": free_avail,
        "percent": percent,
    }
    if device:
        entry["device"] = device
    return entry


def _discover_windows_partitions() -> list[tuple[str, str, str]]:
    """Discover mounted Windows drives via psutil.disk_partitions."""
    discovered: list[tuple[str, str, str]] = []
    for part in psutil.disk_partitions(all=False):
        opts = {opt.strip().lower() for opt in part.opts.split(",") if opt.strip()}
        if "cdrom" in opts or not part.fstype:
            continue
        label = part.mountpoint.rstrip("\\") or part.mountpoint
        device = part.device.rstrip("\\") or label
        discovered.append((part.mountpoint, label, device))
    discovered.sort(key=lambda item: item[1])
    return discovered


def _parse_storage_path_item(entry: str) -> tuple[str, str, str]:
    """Parse a STORAGE_PATHS item, preserving Windows drive letters like C:\\."""
    if os.name == "nt" and len(entry) >= 2 and entry[1] == ":" and entry[0].isalpha():
        rest = entry[2:]
        if ":" in rest:
            path_tail, label = rest.rsplit(":", 1)
            fs_path = entry[:2] + path_tail
            return (fs_path.strip(), label.strip() or fs_path.strip(), "")
        label = entry.rstrip("\\") or entry
        return (entry, label, "")

    if ":" in entry:
        fs_path, label = entry.split(":", 1)
        return (fs_path.strip(), label.strip() or fs_path.strip(), "")

    label = "/" if entry == "/host/rootfs" else entry
    return (entry, label, "")


def collect_storage_metrics(proc_path: str = "/proc") -> dict[str, Any]:
    """Collect storage usage across host storage devices and mount paths.

    Deduplicates by underlying device ID (st_dev) and block device path so
    bind mounts and subvolumes on the same device are not double-counted.
    """
    raw_paths = os.getenv("STORAGE_PATHS", "").strip()
    candidates: list[tuple[str, str, str]] = []

    if raw_paths:
        for item in raw_paths.split(","):
            entry = item.strip()
            if not entry:
                continue
            candidates.append(_parse_storage_path_item(entry))
    elif os.name == "nt":
        candidates.extend(_discover_windows_partitions())
    else:
        host_rootfs = "/host/rootfs"
        rootfs_prefix = host_rootfs if os.path.isdir(host_rootfs) else None
        candidates.extend(_discover_proc_mounts(proc_path, rootfs_prefix))

        if rootfs_prefix:
            candidates.append((host_rootfs, "/", ""))
        else:
            candidates.append(("/", "/", ""))

        extra_root = Path("/host/mounts")
        if extra_root.is_dir():
            for child in sorted(extra_root.iterdir()):
                if child.is_dir():
                    candidates.append((str(child), f"/{child.name}", ""))

    seen_devs: set[int] = set()
    seen_devices: set[str] = set()
    mounts: list[dict[str, Any]] = []
    agg_used = 0
    agg_total = 0
    agg_free = 0

    for fs_path, label, device in candidates:
        if not os.path.exists(fs_path):
            continue
        try:
            dev_id = os.stat(fs_path).st_dev
        except OSError:
            continue
        if dev_id in seen_devs:
            continue
        if device and device in seen_devices:
            continue

        device_label = os.path.basename(device) if device.startswith("/dev/") else device
        usage = _stat_path_usage(fs_path, label, device=device_label)
        if usage is None:
            continue

        seen_devs.add(dev_id)
        if device:
            seen_devices.add(device)
        mounts.append(usage)
        agg_used += usage["used_bytes"]
        agg_total += usage["total_bytes"]
        agg_free += usage["free_bytes"]

    agg_denom = agg_used + agg_free
    agg_percent = round(100.0 * agg_used / agg_denom, 2) if agg_denom > 0 else 0.0

    return {
        "used_bytes": agg_used,
        "total_bytes": agg_total,
        "free_bytes": agg_free,
        "percent": agg_percent,
        "mounts": mounts,
    }


def _parse_optional_float(value: str) -> float | None:
    """Parse float from nvidia-smi output, returning None for N/A fields."""
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("["):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _find_nvidia_smi() -> str | None:
    """Locate nvidia-smi binary on Linux or Windows."""
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if os.name == "nt":
        for candidate in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            if os.path.isfile(candidate):
                return candidate
    return None


def collect_nvidia_gpus() -> list[dict[str, Any]]:
    """Query NVIDIA GPUs via nvidia-smi if available."""
    nvidia_smi = _find_nvidia_smi()
    if not nvidia_smi:
        return []

    cmd = [
        nvidia_smi,
        "--query-gpu=index,name,uuid,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
        "--format=csv,noheader,nounits",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("nvidia-smi execution failed: %s", exc)
        return []

    if proc.returncode != 0 or not proc.stdout.strip():
        return []

    gpus: list[dict[str, Any]] = []
    for line in proc.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        idx_str, name, uuid = parts[0], parts[1], parts[2]
        gpu_util = _parse_optional_float(parts[3])
        mem_used_mib = _parse_optional_float(parts[4])
        mem_total_mib = _parse_optional_float(parts[5])
        temp_c = _parse_optional_float(parts[6]) if len(parts) > 6 else None
        power_w = _parse_optional_float(parts[7]) if len(parts) > 7 else None

        vram_used_bytes = int((mem_used_mib or 0.0) * 1024 * 1024)
        vram_total_bytes = int((mem_total_mib or 0.0) * 1024 * 1024)
        vram_percent = (
            round(100.0 * vram_used_bytes / vram_total_bytes, 2)
            if vram_total_bytes > 0
            else 0.0
        )

        entry: dict[str, Any] = {
            "index": idx_str,
            "name": name or f"GPU-{idx_str}",
            "uuid": uuid or f"gpu-{idx_str}",
            "gpu_percent": round(gpu_util, 2) if gpu_util is not None else 0.0,
            "vram_used_bytes": vram_used_bytes,
            "vram_total_bytes": vram_total_bytes,
            "vram_percent": vram_percent,
        }
        if temp_c is not None:
            entry["temp_celsius"] = round(temp_c, 1)
        if power_w is not None:
            entry["power_watts"] = round(power_w, 2)
        gpus.append(entry)

    return gpus


def _read_int_file(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def collect_amd_sysfs_gpus() -> list[dict[str, Any]]:
    """Query AMD GPUs exposed via Linux DRM sysfs when /sys is available."""
    sys_drm = Path(os.getenv("HOST_SYS", "/host/sys")) / "class" / "drm"
    if not sys_drm.is_dir():
        sys_drm = Path("/sys/class/drm")
    if not sys_drm.is_dir():
        return []

    gpus: list[dict[str, Any]] = []
    seen_pci: set[str] = set()

    for card_dir in sorted(sys_drm.glob("card[0-9]*")):
        if "-" in card_dir.name:
            continue
        device_dir = card_dir / "device"
        busy_path = device_dir / "gpu_busy_percent"
        vram_total_path = device_dir / "mem_info_vram_total"
        vram_used_path = device_dir / "mem_info_vram_used"

        if not (busy_path.is_file() and vram_total_path.is_file() and vram_used_path.is_file()):
            continue

        try:
            pci_key = str(device_dir.resolve())
        except OSError:
            pci_key = str(device_dir)
        if pci_key in seen_pci:
            continue
        seen_pci.add(pci_key)

        gpu_busy = _read_int_file(busy_path)
        vram_total = _read_int_file(vram_total_path)
        vram_used = _read_int_file(vram_used_path)
        if vram_total is None or vram_used is None:
            continue

        idx = str(len(gpus))
        vram_percent = round(100.0 * vram_used / vram_total, 2) if vram_total > 0 else 0.0
        entry: dict[str, Any] = {
            "index": idx,
            "name": f"AMD GPU ({card_dir.name})",
            "uuid": Path(pci_key).name,
            "gpu_percent": float(gpu_busy or 0),
            "vram_used_bytes": vram_used,
            "vram_total_bytes": vram_total,
            "vram_percent": vram_percent,
        }

        hwmon_temps = sorted((device_dir / "hwmon").glob("hwmon*/temp1_input"))
        if hwmon_temps:
            milli_c = _read_int_file(hwmon_temps[0])
            if milli_c is not None:
                entry["temp_celsius"] = round(milli_c / 1000.0, 1)

        gpus.append(entry)

    return gpus


def collect_gpu_metrics() -> list[dict[str, Any]]:
    """Collect GPU and VRAM metrics from NVIDIA or AMD backends."""
    nvidia = collect_nvidia_gpus()
    if nvidia:
        return nvidia
    return collect_amd_sysfs_gpus()


def collect_snapshot(node_name: str, proc_path: str, interval_s: int) -> dict[str, Any]:
    """Collect a full point-in-time snapshot of node hardware metrics."""
    return {
        "node": node_name,
        "timestamp_ns": time.time_ns(),
        "interval_s": interval_s,
        "cpu": collect_cpu_metrics(proc_path),
        "ram": collect_ram_metrics(),
        "storage": collect_storage_metrics(proc_path),
        "gpus": collect_gpu_metrics(),
    }


def create_mqtt_client(
    node_name: str,
    topic_prefix: str,
    username: str | None,
    password: str | None,
) -> mqtt.Client:
    """Create and configure a Paho MQTT client with LWT status."""
    client_id = f"inframonitor-{node_name}-{os.getpid()}"
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )
    if username:
        client.username_pw_set(username, password or None)

    status_topic = f"{topic_prefix}/nodes/{node_name}/status"
    client.will_set(status_topic, payload="offline", qos=1, retain=True)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def on_connect(
        c: mqtt.Client,
        _userdata: Any,
        _flags: mqtt.ConnectFlags,
        reason_code: mqtt.ReasonCode,
        _properties: mqtt.Properties | None,
    ) -> None:
        if reason_code == 0:
            logger.info("Connected to MQTT broker as node '%s'", node_name)
            c.publish(status_topic, payload="online", qos=1, retain=True)
        else:
            logger.warning("MQTT connection failed with reason code: %s", reason_code)

    def on_disconnect(
        _c: mqtt.Client,
        _userdata: Any,
        _disconnect_flags: mqtt.DisconnectFlags,
        reason_code: mqtt.ReasonCode,
        _properties: mqtt.Properties | None,
    ) -> None:
        if reason_code != 0:
            logger.warning("Disconnected from MQTT broker (%s); will reconnect", reason_code)

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    return client


def main() -> int:
    proc_path = configure_host_procfs()
    node_name = resolve_node_name()

    mqtt_host = os.getenv("MQTT_HOST", "mosquitto")
    mqtt_port = int(os.getenv("MQTT_PORT", "1883"))
    mqtt_username = os.getenv("MQTT_USERNAME", "").strip() or None
    mqtt_password = os.getenv("MQTT_PASSWORD", "").strip() or None
    topic_prefix = os.getenv("MQTT_TOPIC_PREFIX", "inframonitor").strip("/") or "inframonitor"
    interval_s = max(1, int(os.getenv("REPORT_INTERVAL", "10")))

    metrics_topic = f"{topic_prefix}/nodes/{node_name}/metrics"
    status_topic = f"{topic_prefix}/nodes/{node_name}/status"

    # Prime psutil CPU counters before the first scheduled sample.
    psutil.cpu_percent(interval=None)
    psutil.cpu_times_percent(interval=None)

    running = True

    def handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal running
        logger.info("Shutdown signal received, stopping node-agent...")
        running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break / console close
        signal.signal(signal.SIGBREAK, handle_signal)

    client = create_mqtt_client(node_name, topic_prefix, mqtt_username, mqtt_password)

    while running:
        try:
            client.connect(mqtt_host, mqtt_port, keepalive=60)
            break
        except OSError as exc:
            logger.warning(
                "Waiting for MQTT broker at %s:%s (%s)...",
                mqtt_host,
                mqtt_port,
                exc,
            )
            time.sleep(3)

    if not running:
        return 0

    client.loop_start()
    gpus_initial = collect_gpu_metrics()
    logger.info(
        "Started InfraMonitor node-agent: node=%s procfs=%s interval=%ss gpus_detected=%d topic=%s",
        node_name,
        proc_path,
        interval_s,
        len(gpus_initial),
        metrics_topic,
    )

    time.sleep(min(1.0, float(interval_s)))

    try:
        while running:
            loop_start = time.monotonic()
            snapshot = collect_snapshot(node_name, proc_path, interval_s)
            payload = json.dumps(snapshot, separators=(",", ":"))
            info = client.publish(metrics_topic, payload=payload, qos=0)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                logger.warning("Failed to queue MQTT message (rc=%s)", info.rc)

            elapsed = time.monotonic() - loop_start
            sleep_for = max(0.5, interval_s - elapsed)
            end_time = time.monotonic() + sleep_for
            while running and time.monotonic() < end_time:
                time.sleep(min(0.5, max(0.0, end_time - time.monotonic())))
    finally:
        try:
            client.publish(status_topic, payload="offline", qos=1, retain=True)
            client.disconnect()
        except Exception:
            pass
        client.loop_stop()

    return 0


if __name__ == "__main__":
    sys.exit(main())
