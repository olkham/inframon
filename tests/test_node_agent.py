import json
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


class TestNodeAgent(unittest.TestCase):
    def test_resolve_node_name_prefers_env(self) -> None:
        with mock.patch.dict(os.environ, {"NODE_NAME": "custom-node-01"}, clear=False):
            self.assertEqual(agent.resolve_node_name(), "custom-node-01")

    def test_resolve_node_name_uses_host_file(self) -> None:
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            tf.write("gpu-box-02\n")
            temp_path = tf.name
        try:
            with mock.patch.dict(
                os.environ,
                {"NODE_NAME": "", "HOST_HOSTNAME_FILE": temp_path},
                clear=False,
            ):
                self.assertEqual(agent.resolve_node_name(), "gpu-box-02")
        finally:
            os.unlink(temp_path)

    def test_collect_cpu_and_ram_metrics(self) -> None:
        cpu = agent.collect_cpu_metrics("/proc")
        ram = agent.collect_ram_metrics()

        self.assertGreaterEqual(cpu["percent"], 0.0)
        self.assertLessEqual(cpu["percent"], 100.0)
        self.assertGreater(cpu["count_logical"], 0)
        self.assertGreater(ram["total_bytes"], 0)
        self.assertGreaterEqual(ram["percent"], 0.0)
        self.assertLessEqual(ram["percent"], 100.0)
        self.assertLessEqual(ram["used_bytes"], ram["total_bytes"])

    def test_collect_storage_metrics_deduplicates_same_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sub = os.path.join(tmpdir, "sub")
            os.makedirs(sub)
            with mock.patch.dict(
                os.environ,
                {"STORAGE_PATHS": f"{tmpdir}:/,{sub}:/sub"},
                clear=False,
            ):
                storage = agent.collect_storage_metrics()

        self.assertEqual(len(storage["mounts"]), 1)
        self.assertEqual(storage["mounts"][0]["mount"], "/")
        self.assertGreater(storage["total_bytes"], 0)
        self.assertEqual(storage["total_bytes"], storage["mounts"][0]["total_bytes"])

    def test_discover_proc_mounts_filters_pseudo_and_keeps_real_devices(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            proc_dir = Path(tmpdir) / "proc"
            proc_dir.mkdir()
            (proc_dir / "mounts").write_text(
                "\n".join(
                    [
                        "/dev/nvme0n1p2 / ext4 rw,relatime 0 0",
                        "/dev/sda1 /mnt/data ext4 rw,relatime 0 0",
                        "/dev/nvme0n1p2 /home btrfs rw,relatime 0 0",
                        "/dev/loop0 /snap/core/123 squashfs ro 0 0",
                        "tmpfs /run tmpfs rw 0 0",
                        "overlay /var/lib/docker/overlay2/abc/merged overlay rw 0 0",
                        "192.168.1.10:/exports/media /mnt/nas\\040share nfs4 rw 0 0",
                    ]
                ),
                encoding="utf-8",
            )
            discovered = agent._discover_proc_mounts(str(proc_dir), "/host/rootfs")

        mounts_only = [(cpath, label, dev) for cpath, label, dev in discovered]
        self.assertEqual(
            mounts_only,
            [
                ("/host/rootfs", "/", "/dev/nvme0n1p2"),
                ("/host/rootfs/home", "/home", "/dev/nvme0n1p2"),
                ("/host/rootfs/mnt/data", "/mnt/data", "/dev/sda1"),
                ("/host/rootfs/mnt/nas share", "/mnt/nas share", "192.168.1.10:/exports/media"),
            ],
        )

    def test_collect_storage_metrics_reports_multiple_devices(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            proc_dir = Path(tmpdir) / "proc"
            rootfs_dir = Path(tmpdir) / "rootfs"
            data_dir = rootfs_dir / "mnt" / "data"
            proc_dir.mkdir()
            data_dir.mkdir(parents=True)

            (proc_dir / "mounts").write_text(
                "\n".join(
                    [
                        "/dev/nvme0n1p2 / ext4 rw 0 0",
                        "/dev/sda1 /mnt/data ext4 rw 0 0",
                    ]
                ),
                encoding="utf-8",
            )

            def fake_stat(path: str):
                dev = 200 if path.endswith("/mnt/data") else 100
                return types.SimpleNamespace(st_dev=dev)

            def fake_statvfs(path: str):
                if path.endswith("/mnt/data"):
                    return types.SimpleNamespace(f_blocks=2000, f_frsize=4096, f_bavail=1000, f_bfree=1000)
                return types.SimpleNamespace(f_blocks=1000, f_frsize=4096, f_bavail=500, f_bfree=500)

            with (
                mock.patch.dict(os.environ, {"STORAGE_PATHS": ""}, clear=False),
                mock.patch("agent.os.path.isdir", side_effect=lambda p: p == "/host/rootfs"),
                mock.patch(
                    "agent._discover_proc_mounts",
                    return_value=[
                        (str(rootfs_dir), "/", "/dev/nvme0n1p2"),
                        (str(data_dir), "/mnt/data", "/dev/sda1"),
                    ],
                ),
                mock.patch("agent.os.path.exists", return_value=True),
                mock.patch("agent.os.stat", side_effect=fake_stat),
                mock.patch("agent.os.statvfs", side_effect=fake_statvfs),
            ):
                storage = agent.collect_storage_metrics(str(proc_dir))

        self.assertEqual(len(storage["mounts"]), 2)
        self.assertEqual(storage["mounts"][0]["device"], "nvme0n1p2")
        self.assertEqual(storage["mounts"][1]["device"], "sda1")
        self.assertEqual(storage["total_bytes"], 3000 * 4096)
        self.assertEqual(storage["used_bytes"], 1500 * 4096)

    def test_collect_nvidia_gpus_parses_csv_and_na(self) -> None:
        sample_stdout = (
            "0, NVIDIA GeForce RTX 4090, GPU-1111, 75, 12288, 24564, 68, 310.50\n"
            "1, NVIDIA T4, GPU-2222, [N/A], 1024, 15360, 52, [Not Supported]\n"
        )
        fake_proc = types.SimpleNamespace(returncode=0, stdout=sample_stdout)
        with (
            mock.patch("agent.shutil.which", return_value="/usr/bin/nvidia-smi"),
            mock.patch("agent.subprocess.run", return_value=fake_proc),
        ):
            gpus = agent.collect_nvidia_gpus()

        self.assertEqual(len(gpus), 2)
        self.assertEqual(gpus[0]["name"], "NVIDIA GeForce RTX 4090")
        self.assertEqual(gpus[0]["gpu_percent"], 75.0)
        self.assertEqual(gpus[0]["vram_used_bytes"], 12288 * 1024 * 1024)
        self.assertEqual(gpus[0]["vram_total_bytes"], 24564 * 1024 * 1024)
        self.assertEqual(gpus[0]["temp_celsius"], 68.0)
        self.assertEqual(gpus[0]["power_watts"], 310.5)

        self.assertEqual(gpus[1]["gpu_percent"], 0.0)
        self.assertEqual(gpus[1]["vram_used_bytes"], 1024 * 1024 * 1024)
        self.assertNotIn("power_watts", gpus[1])

    def test_collect_amd_sysfs_gpus(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dev_dir = Path(tmpdir) / "class" / "drm" / "card0" / "device"
            hwmon_dir = dev_dir / "hwmon" / "hwmon0"
            hwmon_dir.mkdir(parents=True)
            (dev_dir / "gpu_busy_percent").write_text("42\n", encoding="utf-8")
            (dev_dir / "mem_info_vram_total").write_text(str(8 * 1024**3), encoding="utf-8")
            (dev_dir / "mem_info_vram_used").write_text(str(2 * 1024**3), encoding="utf-8")
            (hwmon_dir / "temp1_input").write_text("58000\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOST_SYS": tmpdir}, clear=False):
                gpus = agent.collect_amd_sysfs_gpus()

        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["gpu_percent"], 42.0)
        self.assertEqual(gpus[0]["vram_percent"], 25.0)
        self.assertEqual(gpus[0]["temp_celsius"], 58.0)

    def test_collect_snapshot_serializable(self) -> None:
        with (
            mock.patch("agent.collect_nvidia_gpus", return_value=[]),
            mock.patch("agent.collect_amd_sysfs_gpus", return_value=[]),
        ):
            snap = agent.collect_snapshot("test-node", "/proc", 10)
        encoded = json.dumps(snap)
        decoded = json.loads(encoded)
        self.assertEqual(decoded["node"], "test-node")
        self.assertIn("cpu", decoded)
        self.assertIn("ram", decoded)
        self.assertIn("storage", decoded)
        self.assertEqual(decoded["gpus"], [])


if __name__ == "__main__":
    unittest.main()
