#!/usr/bin/env bash
set -euo pipefail

usage() {
    echo "Usage: sudo ./install.sh [--config /path/to/node-agent.env]"
}

config_source=
if [[ $# -gt 0 ]]; then
    if [[ $# -ne 2 || $1 != --config || -z $2 ]]; then
        usage >&2
        exit 1
    fi
    config_source=$2
fi

if [[ $(id -u) -ne 0 ]]; then
    echo "Run this installer as root (for example, with sudo)." >&2
    exit 1
fi
if [[ ! -d /run/systemd/system ]] || ! command -v systemctl >/dev/null; then
    echo "This installer requires a running systemd system." >&2
    exit 1
fi
if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    echo "Python 3.10 or newer is required." >&2
    exit 1
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
agent_dir="$script_dir/services/node_agent"
install_dir=/opt/inframonitor/node-agent
config_dir=/etc/inframonitor
config_file="$config_dir/node-agent.env"
unit_file=/etc/systemd/system/inframonitor-node-agent.service

if [[ -n $config_source && ! -f $config_source ]]; then
    echo "Configuration file not found: $config_source" >&2
    exit 1
fi
if [[ -n $config_source && -e $config_file ]]; then
    echo "Configuration already exists at $config_file; edit it directly instead." >&2
    exit 1
fi

install -d -m 755 "$install_dir" "$config_dir"
install -m 644 "$agent_dir/agent.py" "$agent_dir/requirements.txt" "$install_dir/"
if [[ ! -e $config_file ]]; then
    install -m 600 "${config_source:-$agent_dir/linux/node-agent.env}" "$config_file"
fi

python3 -m venv "$install_dir/.venv"
"$install_dir/.venv/bin/python" -m pip install -r "$install_dir/requirements.txt"
install -m 644 "$agent_dir/linux/inframonitor-node-agent.service" "$unit_file"
systemctl daemon-reload
systemctl enable inframonitor-node-agent.service
systemctl restart inframonitor-node-agent.service

echo "InfraMonitor node agent installed. Configuration: $config_file"
echo "Check status: systemctl status inframonitor-node-agent.service"
