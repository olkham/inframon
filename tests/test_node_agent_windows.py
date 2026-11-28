"""Windows code paths of the node agent, exercised on any OS by simulating os.name == "nt"."""

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

# Allow importing node_agent/agent.py when paho-mqtt is only installed in the container image.
if "paho" not in sys.modules:
    paho_mod = types.ModuleType("paho")
    mqtt_mod = types.ModuleType("paho.mqtt")
    client_mod = types.ModuleType("paho.mqtt.client")
    client_mod.Client = object
    client_mod.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    client_mod.MQTT_ERR_SUCCESS = 0
    sys.modules["paho"] = paho_mod
    sys.modules["paho.mqtt"] = mqtt_mod
    sys.modules["paho.mqtt.client"] = client_mod

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "node_agent"))
import agent  # noqa: E402


def _part(device: str, mountpoint: str, fstype: str, opts: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(device=device, mountpoint=mountpoint, fstype=fstype, opts=opts)


def _as_windows():
    return mock.patch.object(agent.os, "name", "nt")


class WindowsNodeAgentTests(unittest.TestCase):
    def test_configure_host_procfs_skips_procfs_on_windows(self) -> None:
        with _as_windows():
            self.assertEqual(agent.configure_host_procfs(), "windows")

    def test_parse_storage_path_item_handles_drive_letters(self) -> None:
        with _as_windows():
            self.assertEqual(agent._parse_storage_path_item("C:\\"), ("C:\\", "C:", ""))
            self.assertEqual(agent._parse_storage_path_item("D:"), ("D:", "D:", ""))
            self.assertEqual(
                agent._parse_storage_path_item("C:\\:System"), ("C:\\", "System", "")
            )
            self.assertEqual(
                agent._parse_storage_path_item("E:\\Media:Media"), ("E:\\Media", "Media", "")
            )

    def test_discover_windows_partitions_skips_cdrom_and_unformatted(self) -> None:
        parts = [
            _part("D:\\", "D:\\", "NTFS", "rw,fixed"),
            _part("C:\\", "C:\\", "NTFS", "rw,fixed"),
            _part("E:\\", "E:\\", "CDFS", "ro,cdrom"),
            _part("F:\\", "F:\\", "", "rw,removable"),
        ]
        with mock.patch.object(agent.psutil, "disk_partitions", return_value=parts):
            discovered = agent._discover_windows_partitions()

        self.assertEqual(discovered, [("C:\\", "C:", "C:"), ("D:\\", "D:", "D:")])

    def test_collect_storage_metrics_uses_partitions_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            discovered = [(tmpdir, "C:", "C:")]
            with (
                _as_windows(),
                mock.patch.dict(os.environ, {"STORAGE_PATHS": ""}, clear=False),
                mock.patch.object(agent, "_discover_windows_partitions", return_value=discovered),
                mock.patch.object(agent, "_discover_proc_mounts") as proc_mounts,
            ):
                storage = agent.collect_storage_metrics("windows")

        proc_mounts.assert_not_called()
        self.assertEqual(len(storage["mounts"]), 1)
        self.assertEqual(storage["mounts"][0]["mount"], "C:")
        self.assertEqual(storage["mounts"][0]["device"], "C:")
        self.assertGreater(storage["total_bytes"], 0)

    def test_stat_path_usage_falls_back_to_disk_usage_without_statvfs(self) -> None:
        usage = types.SimpleNamespace(total=1000, used=250, free=750, percent=25.0)
        saved = getattr(os, "statvfs", None)
        if saved is not None:
            del os.statvfs
        try:
            with mock.patch.object(agent.psutil, "disk_usage", return_value=usage):
                entry = agent._stat_path_usage("C:\\", "C:", device="C:")
        finally:
            if saved is not None:
                os.statvfs = saved

        self.assertEqual(
            entry,
            {
                "mount": "C:",
                "used_bytes": 250,
                "total_bytes": 1000,
                "free_bytes": 750,
                "percent": 25.0,
                "device": "C:",
            },
        )

    def test_cpu_metrics_omit_iowait_when_unavailable(self) -> None:
        win_times = types.SimpleNamespace(user=10.0, system=5.0, idle=85.0, interrupt=0.0, dpc=0.0)
        with (
            _as_windows(),
            mock.patch.object(agent.psutil, "cpu_times_percent", return_value=win_times),
            mock.patch.object(agent.psutil, "getloadavg", return_value=(1.5, 1.0, 0.5)),
        ):
            cpu = agent.collect_cpu_metrics("windows")

        self.assertNotIn("iowait_percent", cpu)
        self.assertEqual(cpu["user_percent"], 10.0)
        self.assertEqual((cpu["load_1m"], cpu["load_5m"], cpu["load_15m"]), (1.5, 1.0, 0.5))

    def test_load_averages_fall_back_to_zero_on_error(self) -> None:
        with (
            _as_windows(),
            mock.patch.object(agent.psutil, "getloadavg", side_effect=OSError("unsupported")),
        ):
            self.assertEqual(agent.read_load_averages("windows"), (0.0, 0.0, 0.0))

    def test_find_nvidia_smi_checks_windows_install_paths(self) -> None:
        expected = r"C:\Windows\System32\nvidia-smi.exe"
        with (
            _as_windows(),
            mock.patch.object(agent.shutil, "which", return_value=None),
            mock.patch.object(agent.os.path, "isfile", side_effect=lambda p: p == expected),
        ):
            self.assertEqual(agent._find_nvidia_smi(), expected)


if __name__ == "__main__":
    unittest.main()
