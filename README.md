# InfraMonitor

Lightweight Dockerized server fleet monitoring stack with **MQTT (Eclipse Mosquitto)**, **InfluxDB 2.7**, a custom **MQTT-to-InfluxDB Ingester**, **Grafana**, and a custom **Node Agent** reporting **CPU, RAM, GPU, VRAM, and Storage** usage with a pre-provisioned **7-day historical dashboard**.

## Architecture

```text
[Node Agent(s)] --(MQTT JSON)--> [Mosquitto] --> [Ingester] --> [InfluxDB 2.7 (30d retention)] <--(Flux)-- [Grafana (7d view)]
```

- **Mosquitto (`eclipse-mosquitto:2`)**: Receives metric snapshots on `inframonitor/nodes/<node>/metrics`.
- **Ingester (`services/ingester`)**: Subscribes to MQTT and batch-writes `system`, `storage`, and `gpu` measurements to InfluxDB v2.
- **InfluxDB (`influxdb:2.7`)**: Auto-initialized time-series database with `30d` retention (configurable).
- **Grafana (`grafana/grafana:11.3.0`)**: Pre-provisioned datasource and 5 dashboards (all defaulting to `now-7d` to `now` with cross-dashboard links):
  - **InfraMonitor — Fleet Summary** (default home dashboard: fleet stats, node summary table with totals, CPU, GPU, aggregated RAM & Storage)
  - **InfraMonitor — RAM & Memory** (aggregated & per-node RAM vs total capacity, available memory, swap)
  - **InfraMonitor — Storage & Disks** (per-device usage & free space, aggregated storage capacity, device breakdown table)
  - **InfraMonitor — CPU & GPU Compute** (CPU breakdown, load averages, per-GPU utilization, VRAM capacity, temperature & power)
  - **InfraMonitor — Device Availability** (GitHub-style matrix: one row per device, a fixed number of time-bucket columns (`Columns` variable, default 56) spread evenly across the selected time range; green = device reported in that bucket, red = not seen)
- **Node Agent (`services/node_agent`)**: Collects host CPU, RAM, Storage, and GPU/VRAM metrics using host `/proc`, `/sys`, `/`, and `nvidia-smi` or AMD DRM sysfs.

## Quick Start

### Option 1: Single Command (Dashboard + Local Node Agent)

Start the entire stack on one server:

```bash
docker compose up -d
```

Open Grafana at **http://localhost:3000** (anonymous viewer access is enabled by default; default admin credentials are `admin` / `admin`).

### Option 2: Split Deployment (Central Dashboard + Multiple Nodes)

On your central monitoring server:

```bash
docker compose -f docker.dash.yaml up -d
```

On each monitored server node, set `MQTT_HOST` in `.env` (or pass it inline) to your dashboard server's IP/hostname:

```bash
MQTT_HOST=192.168.1.50 docker compose -f docker.node.yaml up -d
```

### Enabling NVIDIA GPU & VRAM Monitoring

On nodes with NVIDIA GPUs and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html) installed, include `docker.node.nvidia.yaml`:

```bash
# Single-host all-in-one with NVIDIA GPU:
docker compose -f compose.yaml -f docker.node.nvidia.yaml up -d

# Dedicated node with NVIDIA GPU:
MQTT_HOST=192.168.1.50 docker compose -f docker.node.yaml -f docker.node.nvidia.yaml up -d
```

AMD GPUs using the Linux `amdgpu` driver are detected automatically from `/sys/class/drm` without extra flags.

### Native Linux Nodes

On Linux hosts running systemd, install the node agent without Docker or the NVIDIA Container Toolkit. The dashboard and MQTT broker must be running separately and reachable from the node. Requirements: Python 3.10+, Python's `venv` and `pip` modules, and access to the Python packages in `services/node_agent/requirements.txt`.

From a copy of this repository, create a systemd environment file and install the service:

```bash
cp services/node_agent/linux/node-agent.env node-agent.env
chmod 600 node-agent.env
# Edit node-agent.env: set MQTT_HOST to the dashboard server's address.
sudo ./install.sh --config node-agent.env
```

Alternatively, run `sudo ./install.sh` to use the default configuration (MQTT on localhost). The service starts immediately and at boot. It runs as root, and its configuration is stored in `/etc/inframonitor/node-agent.env` with permissions restricted to root; keep any source configuration containing credentials private as well. Configuration uses systemd `EnvironmentFile` syntax, not shell syntax. Edit that file and run `sudo systemctl restart inframonitor-node-agent` to apply changes. Re-running the installer updates the agent and dependencies without overwriting existing configuration; omit `--config` on subsequent runs.

Check the service with `systemctl status inframonitor-node-agent` and its logs with `journalctl -u inframonitor-node-agent`. To stop and disable it, run `sudo systemctl disable --now inframonitor-node-agent`.

NVIDIA GPU metrics require a working NVIDIA driver and `nvidia-smi` on the host's standard PATH; AMD metrics use the Linux `amdgpu` sysfs interface. Native Linux storage mounts are discovered automatically; set `STORAGE_PATHS` in the configuration to select specific paths.

### Windows Nodes

Run the node agent **natively** on Windows hosts, not in Docker. Docker Desktop runs containers inside a Linux VM, so a containerized agent would report the VM's metrics instead of the host's. The dashboard stack itself (`docker.dash.yaml`) runs fine under Docker Desktop.

Requirements: Windows 10/11 or Server 2016+, [Python 3.10+](https://www.python.org/downloads/windows/), and a copy of this repository (at least `services/node_agent`).

```powershell
# Foreground (Ctrl+C to stop). Creates services\node_agent\.venv and installs requirements on first run.
powershell -ExecutionPolicy Bypass -File services\node_agent\windows\node-agent.ps1 -MqttHost 192.168.1.50

# Install as a Scheduled Task that starts at boot as SYSTEM and restarts on failure (elevated PowerShell):
powershell -ExecutionPolicy Bypass -File services\node_agent\windows\node-agent.ps1 -MqttHost 192.168.1.50 -Install

# After installation, the node agent will run as a Scheduled Task and start automatically at boot. You can stop it by uninstalling the task as shown below. Or check the status of the task in the Task Scheduler.
Check status with: Get-ScheduledTask -TaskName 'InfraMonitor Node Agent' | Get-ScheduledTaskInfo

# Remove it (elevated PowerShell):
powershell -ExecutionPolicy Bypass -File services\node_agent\windows\node-agent.ps1 -Uninstall
```

The script also accepts `-NodeName`, `-MqttPort`, `-MqttUsername`, `-MqttPassword`, `-TopicPrefix`, `-ReportInterval`, `-StoragePaths` and `-LogLevel`, which default to the matching environment variables. With `-Install`, these settings, including any MQTT password, are stored in the task's command line, where administrators can read them.

Platform differences on Windows:

- **Storage**: every fixed drive (`C:`, `D:`, …) is reported automatically. Optical and unformatted drives are skipped. To choose drives yourself, set `-StoragePaths "C:\,D:\Data:Data"` (path, then an optional `:label`).
- **GPU**: NVIDIA GPUs are read through `nvidia-smi`, which ships with the NVIDIA driver. AMD GPUs are not supported on Windows.
- **CPU**: `iowait` does not exist on Windows and is omitted. Load averages are estimated by psutil from the processor queue length and read `0` for the first few seconds after start.

## Monitoring Extra Storage Mounts

By default, the node agent monitors the host root filesystem (`/`). To monitor additional host disks (for example `/mnt/data` and `/mnt/nvme`), mount them under `/host/mounts/<name>:ro` in `compose.yaml` or `docker.node.yaml`:

```yaml
    volumes:
      - /mnt/data:/host/mounts/data:ro
      - /mnt/nvme:/host/mounts/nvme:ro
```

## Configuration

See [`.env.example`](.env.example) for all environment variables (`MQTT_HOST`, `MQTT_PORT`, `NODE_NAME`, `REPORT_INTERVAL`, `INFLUXDB_RETENTION`, `GRAFANA_PORT`, etc.).
