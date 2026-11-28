import sys
import types
import unittest
from pathlib import Path
from unittest import mock

if "paho" not in sys.modules:
    paho_mod = types.ModuleType("paho")
    mqtt_mod = types.ModuleType("paho.mqtt")
    client_mod = types.ModuleType("paho.mqtt.client")
    client_mod.Client = object
    client_mod.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    sys.modules["paho"] = paho_mod
    sys.modules["paho.mqtt"] = mqtt_mod
    sys.modules["paho.mqtt.client"] = client_mod

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "ingester"))
import ingester  # noqa: E402


class TestIngester(unittest.TestCase):
    def test_line_protocol_escaping_and_types(self) -> None:
        line = ingester.build_line(
            "gpu",
            {"node": "gpu server=1", "gpu_name": "NVIDIA RTX 4090, OC"},
            {"gpu_percent": 65.5, "vram_used_bytes": 4294967296},
            1732811154000000000,
        )
        self.assertIsNotNone(line)
        assert line is not None
        self.assertIn("gpu_name=NVIDIA\\ RTX\\ 4090\\,\\ OC", line)
        self.assertIn("node=gpu\\ server\\=1", line)
        self.assertIn("gpu_percent=65.5", line)
        self.assertIn("vram_used_bytes=4294967296i", line)
        self.assertTrue(line.endswith("1732811154000000000"))

    def test_payload_to_lines_with_gpus_and_mounts(self) -> None:
        payload = {
            "node": "ml-01",
            "timestamp_ns": 1732811154000000000,
            "cpu": {
                "percent": 32.5,
                "user_percent": 25.0,
                "system_percent": 5.0,
                "iowait_percent": 2.5,
                "count_logical": 16,
                "count_physical": 8,
                "load_1m": 1.2,
                "load_5m": 1.0,
                "load_15m": 0.8,
            },
            "ram": {
                "used_bytes": 1000,
                "total_bytes": 4000,
                "available_bytes": 3000,
                "percent": 25.0,
                "swap_used_bytes": 0,
                "swap_total_bytes": 1000,
                "swap_percent": 0.0,
            },
            "storage": {
                "used_bytes": 5000,
                "total_bytes": 10000,
                "free_bytes": 5000,
                "percent": 50.0,
                "mounts": [
                    {
                        "mount": "/",
                        "device": "nvme0n1p2",
                        "used_bytes": 5000,
                        "total_bytes": 10000,
                        "free_bytes": 5000,
                        "percent": 50.0,
                    }
                ],
            },
            "gpus": [
                {
                    "index": "0",
                    "name": "NVIDIA A100",
                    "uuid": "GPU-abc",
                    "gpu_percent": 80.0,
                    "vram_used_bytes": 40000000000,
                    "vram_total_bytes": 80000000000,
                    "vram_percent": 50.0,
                    "temp_celsius": 61.0,
                    "power_watts": 210.0,
                }
            ],
        }
        lines = ingester.payload_to_lines(payload)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("system,node=ml-01 "))
        self.assertIn("gpu_count=1i", lines[0])
        self.assertIn("vram_percent=50", lines[0])
        self.assertTrue(lines[1].startswith("storage,device=nvme0n1p2,mount=/,node=ml-01 "))
        self.assertTrue(lines[2].startswith("gpu,gpu_index=0,gpu_name=NVIDIA\\ A100,gpu_uuid=GPU-abc,node=ml-01 "))

    def test_payload_to_lines_cpu_only_node(self) -> None:
        payload = {
            "node": "web-01",
            "timestamp_ns": 1732811154000000000,
            "cpu": {"percent": 10.0},
            "ram": {"used_bytes": 100, "total_bytes": 1000, "percent": 10.0},
            "storage": {"used_bytes": 200, "total_bytes": 1000, "percent": 20.0, "mounts": []},
            "gpus": [],
        }
        lines = ingester.payload_to_lines(payload)
        self.assertEqual(len(lines), 1)
        self.assertIn("gpu_count=0i", lines[0])
        self.assertNotIn("vram_used_bytes", lines[0])

    def test_influx_writer_flush_posts_to_api(self) -> None:
        writer = ingester.InfluxWriter(
            url="http://influxdb:8086",
            org="inframonitor",
            bucket="metrics",
            token="test-token",
        )
        fake_resp = types.SimpleNamespace(status_code=204, text="")
        with mock.patch.object(writer.session, "post", return_value=fake_resp) as mock_post:
            ok = writer._flush(["system,node=n1 cpu_percent=5.0 1000"])
        self.assertTrue(ok)
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["params"]["bucket"], "metrics")
        self.assertEqual(kwargs["headers"]["Authorization"], "Token test-token")
        writer.session.close()


if __name__ == "__main__":
    unittest.main()
