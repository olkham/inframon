#!/usr/bin/env python3
"""MQTT-to-InfluxDB v2 metrics ingester for InfraMonitor.

Subscribes to node metric payloads on MQTT, formats them into InfluxDB Line
Protocol (measurements: system, storage, gpu), and writes batches to InfluxDB.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import signal
import sys
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt
import requests

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ingester")

HEALTH_FILE = "/tmp/ingester.healthy"


def escape_measurement(value: str) -> str:
    """Escape measurement names per InfluxDB Line Protocol."""
    return value.replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ")


def escape_tag(value: Any) -> str:
    """Escape tag keys and tag values per InfluxDB Line Protocol."""
    text = str(value).strip() or "unknown"
    return (
        text.replace("\\", "\\\\")
        .replace(",", "\\,")
        .replace("=", "\\=")
        .replace(" ", "\\ ")
    )


def format_field_value(value: Any) -> str | None:
    """Format a field value with explicit InfluxDB Line Protocol typing."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        if value != value:  # NaN guard
            return None
        return f"{value:.4f}".rstrip("0").rstrip(".") if "." in f"{value:.4f}" else str(value)
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def build_line(
    measurement: str,
    tags: dict[str, Any],
    fields: dict[str, Any],
    timestamp_ns: int,
) -> str | None:
    """Build a single InfluxDB Line Protocol record."""
    formatted_fields: list[str] = []
    for k, v in fields.items():
        fv = format_field_value(v)
        if fv is not None:
            formatted_fields.append(f"{escape_tag(k)}={fv}")

    if not formatted_fields:
        return None

    tag_str = ",".join(
        f"{escape_tag(k)}={escape_tag(v)}"
        for k, v in sorted(tags.items())
        if v is not None and str(v).strip() != ""
    )
    prefix = f"{escape_measurement(measurement)},{tag_str}" if tag_str else escape_measurement(measurement)
    return f"{prefix} {','.join(formatted_fields)} {timestamp_ns}"


def payload_to_lines(payload: dict[str, Any]) -> list[str]:
    """Convert a node-agent JSON payload into InfluxDB Line Protocol lines."""
    node = str(payload.get("node", "")).strip()
    if not node:
        raise ValueError("Missing 'node' field in metrics payload")

    ts_ns = int(payload.get("timestamp_ns") or time.time_ns())
    cpu = payload.get("cpu") or {}
    ram = payload.get("ram") or {}
    storage = payload.get("storage") or {}
    gpus = payload.get("gpus") or []

    lines: list[str] = []

    system_fields: dict[str, Any] = {
        "cpu_percent": float(cpu["percent"]) if "percent" in cpu else None,
        "cpu_user_percent": float(cpu["user_percent"]) if "user_percent" in cpu else None,
        "cpu_system_percent": float(cpu["system_percent"]) if "system_percent" in cpu else None,
        "cpu_iowait_percent": float(cpu["iowait_percent"]) if "iowait_percent" in cpu else None,
        "cpu_count_logical": int(cpu["count_logical"]) if "count_logical" in cpu else None,
        "cpu_count_physical": int(cpu["count_physical"]) if "count_physical" in cpu else None,
        "load_1m": float(cpu["load_1m"]) if "load_1m" in cpu else None,
        "load_5m": float(cpu["load_5m"]) if "load_5m" in cpu else None,
        "load_15m": float(cpu["load_15m"]) if "load_15m" in cpu else None,
        "ram_used_bytes": int(ram["used_bytes"]) if "used_bytes" in ram else None,
        "ram_total_bytes": int(ram["total_bytes"]) if "total_bytes" in ram else None,
        "ram_available_bytes": int(ram["available_bytes"]) if "available_bytes" in ram else None,
        "ram_percent": float(ram["percent"]) if "percent" in ram else None,
        "swap_used_bytes": int(ram["swap_used_bytes"]) if "swap_used_bytes" in ram else None,
        "swap_total_bytes": int(ram["swap_total_bytes"]) if "swap_total_bytes" in ram else None,
        "swap_percent": float(ram["swap_percent"]) if "swap_percent" in ram else None,
        "storage_used_bytes": int(storage["used_bytes"]) if "used_bytes" in storage else None,
        "storage_total_bytes": int(storage["total_bytes"]) if "total_bytes" in storage else None,
        "storage_free_bytes": int(storage["free_bytes"]) if "free_bytes" in storage else None,
        "storage_percent": float(storage["percent"]) if "percent" in storage else None,
        "gpu_count": len(gpus),
    }

    if gpus:
        gpu_utils = [float(g.get("gpu_percent", 0.0)) for g in gpus]
        vram_used_sum = sum(int(g.get("vram_used_bytes", 0)) for g in gpus)
        vram_total_sum = sum(int(g.get("vram_total_bytes", 0)) for g in gpus)
        vram_pct = (100.0 * vram_used_sum / vram_total_sum) if vram_total_sum > 0 else 0.0
        system_fields.update(
            {
                "gpu_percent": sum(gpu_utils) / len(gpu_utils),
                "vram_used_bytes": vram_used_sum,
                "vram_total_bytes": vram_total_sum,
                "vram_percent": round(vram_pct, 2),
            }
        )

    sys_line = build_line("system", {"node": node}, system_fields, ts_ns)
    if sys_line:
        lines.append(sys_line)

    for mount_entry in storage.get("mounts") or []:
        mount_name = str(mount_entry.get("mount", "/"))
        mount_tags: dict[str, Any] = {"node": node, "mount": mount_name}
        device_name = str(mount_entry.get("device", "")).strip()
        if device_name:
            mount_tags["device"] = device_name
        mount_line = build_line(
            "storage",
            mount_tags,
            {
                "used_bytes": int(mount_entry.get("used_bytes", 0)),
                "total_bytes": int(mount_entry.get("total_bytes", 0)),
                "free_bytes": int(mount_entry.get("free_bytes", 0)),
                "percent": float(mount_entry.get("percent", 0.0)),
            },
            ts_ns,
        )
        if mount_line:
            lines.append(mount_line)

    for gpu in gpus:
        gpu_fields: dict[str, Any] = {
            "gpu_percent": float(gpu.get("gpu_percent", 0.0)),
            "vram_used_bytes": int(gpu.get("vram_used_bytes", 0)),
            "vram_total_bytes": int(gpu.get("vram_total_bytes", 0)),
            "vram_percent": float(gpu.get("vram_percent", 0.0)),
        }
        if "temp_celsius" in gpu and gpu["temp_celsius"] is not None:
            gpu_fields["temp_celsius"] = float(gpu["temp_celsius"])
        if "power_watts" in gpu and gpu["power_watts"] is not None:
            gpu_fields["power_watts"] = float(gpu["power_watts"])

        gpu_line = build_line(
            "gpu",
            {
                "node": node,
                "gpu_index": str(gpu.get("index", "0")),
                "gpu_name": str(gpu.get("name", "GPU")),
                "gpu_uuid": str(gpu.get("uuid", f"gpu-{gpu.get('index', '0')}")),
            },
            gpu_fields,
            ts_ns,
        )
        if gpu_line:
            lines.append(gpu_line)

    return lines


class InfluxWriter:
    """Batched HTTP writer for InfluxDB v2 /api/v2/write."""

    def __init__(
        self,
        url: str,
        org: str,
        bucket: str,
        token: str,
        batch_size: int = 200,
        flush_interval_s: float = 2.0,
    ) -> None:
        self.write_url = f"{url.rstrip('/')}/api/v2/write"
        self.params = {"org": org, "bucket": bucket, "precision": "ns"}
        self.headers = {
            "Authorization": f"Token {token}",
            "Content-Type": "text/plain; charset=utf-8",
        }
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self.queue: queue.Queue[str] = queue.Queue(maxsize=10000)
        self.session = requests.Session()
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=5)
        self.session.close()

    def enqueue(self, lines: list[str]) -> None:
        for line in lines:
            try:
                self.queue.put_nowait(line)
            except queue.Full:
                try:
                    self.queue.get_nowait()
                    self.queue.put_nowait(line)
                except queue.Empty:
                    pass

    def _flush(self, batch: list[str]) -> bool:
        if not batch:
            return True
        body = "\n".join(batch)
        for attempt in range(3):
            try:
                resp = self.session.post(
                    self.write_url,
                    params=self.params,
                    headers=self.headers,
                    data=body.encode("utf-8"),
                    timeout=10,
                )
                if 200 <= resp.status_code < 300:
                    return True
                logger.warning(
                    "InfluxDB write returned %s: %s",
                    resp.status_code,
                    resp.text[:300],
                )
            except requests.RequestException as exc:
                logger.warning("InfluxDB write error (attempt %d): %s", attempt + 1, exc)
            time.sleep(min(2 ** attempt, 4))
        return False

    def _run(self) -> None:
        batch: list[str] = []
        last_flush = time.monotonic()

        while not self._stop_event.is_set() or not self.queue.empty():
            timeout = max(0.1, self.flush_interval_s - (time.monotonic() - last_flush))
            try:
                line = self.queue.get(timeout=timeout)
                batch.append(line)
                while len(batch) < self.batch_size:
                    try:
                        batch.append(self.queue.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                pass

            now = time.monotonic()
            if batch and (
                len(batch) >= self.batch_size
                or (now - last_flush) >= self.flush_interval_s
                or self._stop_event.is_set()
            ):
                self._flush(batch)
                batch.clear()
                last_flush = now


def touch_health_file() -> None:
    try:
        with open(HEALTH_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        pass


def main() -> int:
    mqtt_host = os.getenv("MQTT_HOST", "mosquitto")
    mqtt_port = int(os.getenv("MQTT_PORT", "1883"))
    mqtt_username = os.getenv("MQTT_USERNAME", "").strip() or None
    mqtt_password = os.getenv("MQTT_PASSWORD", "").strip() or None
    topic_prefix = os.getenv("MQTT_TOPIC_PREFIX", "inframonitor").strip("/") or "inframonitor"
    metrics_topic = f"{topic_prefix}/nodes/+/metrics"

    influx_url = os.getenv("INFLUXDB_URL", "http://influxdb:8086")
    influx_org = os.getenv("INFLUXDB_ORG", "inframonitor")
    influx_bucket = os.getenv("INFLUXDB_BUCKET", "metrics")
    influx_token = os.getenv("INFLUXDB_TOKEN", "inframonitor-super-secret-token")

    writer = InfluxWriter(
        url=influx_url,
        org=influx_org,
        bucket=influx_bucket,
        token=influx_token,
    )
    writer.start()

    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"inframonitor-ingester-{os.getpid()}",
    )
    if mqtt_username:
        client.username_pw_set(mqtt_username, mqtt_password or None)
    client.reconnect_delay_set(min_delay=1, max_delay=30)

    def on_connect(
        c: mqtt.Client,
        _userdata: Any,
        _flags: mqtt.ConnectFlags,
        reason_code: mqtt.ReasonCode,
        _properties: mqtt.Properties | None,
    ) -> None:
        if reason_code == 0:
            logger.info("Connected to MQTT broker; subscribing to %s", metrics_topic)
            c.subscribe(metrics_topic, qos=0)
            touch_health_file()
        else:
            logger.warning("MQTT connection failed: %s", reason_code)

    def on_message(
        _c: mqtt.Client,
        _userdata: Any,
        msg: mqtt.MQTTMessage,
    ) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
            lines = payload_to_lines(payload)
            if lines:
                writer.enqueue(lines)
                touch_health_file()
        except Exception as exc:
            logger.warning("Failed to process message on %s: %s", msg.topic, exc)

    client.on_connect = on_connect
    client.on_message = on_message

    running = True

    def handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal running
        logger.info("Shutdown signal received, flushing buffered metrics...")
        running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    while running:
        try:
            client.connect(mqtt_host, mqtt_port, keepalive=60)
            break
        except OSError as exc:
            logger.warning("Waiting for MQTT broker at %s:%s (%s)...", mqtt_host, mqtt_port, exc)
            time.sleep(3)

    if not running:
        writer.stop()
        return 0

    client.loop_start()
    try:
        while running:
            time.sleep(1)
    finally:
        try:
            client.disconnect()
        except Exception:
            pass
        client.loop_stop()
        writer.stop()

    return 0


if __name__ == "__main__":
    sys.exit(main())
