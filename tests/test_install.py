import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class TestLinuxInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.root / "systemd-running").mkdir()
        (self.root / "systemd-units").mkdir()
        (self.root / "services").symlink_to(ROOT / "services", target_is_directory=True)
        self.install_dir = self.root / "opt/node-agent"
        self.config_dir = self.root / "etc/inframonitor"
        self.unit_file = self.root / "systemd-units/inframonitor-node-agent.service"
        script = (ROOT / "install.sh").read_text()
        for original, replacement in (
            ("/run/systemd/system", str(self.root / "systemd-running")),
            ("/opt/inframonitor/node-agent", str(self.install_dir)),
            ("/etc/inframonitor", str(self.config_dir)),
            ("/etc/systemd/system/inframonitor-node-agent.service", str(self.unit_file)),
        ):
            script = script.replace(original, replacement)
        self.script = self.root / "install.sh"
        self.script.write_text(script)
        self.command("id", 'echo 0\n')
        self.command(
            "python3",
            'if [ "$1" = "-c" ]; then exit 0; fi\n'
            'mkdir -p "$3/bin"\n'
            "printf '#!/bin/sh\\nexit \"${FAIL_PIP:-0}\"\\n' > \"$3/bin/python\"\n"
            'chmod +x "$3/bin/python"\n',
        )
        self.command("systemctl", 'printf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\n')
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "SYSTEMCTL_LOG": str(self.root / "systemctl.log"),
        }

    def command(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def run_installer(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.script), *args],
            env={**self.env, **env},
            text=True,
            capture_output=True,
        )

    def test_install_and_reinstall_preserve_configuration(self) -> None:
        source = self.root / "custom.env"
        source.write_text("MQTT_HOST=broker.example\nMQTT_PASSWORD='secret value'\n")
        result = self.run_installer("--config", str(source))
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.config_dir / "node-agent.env"
        self.assertEqual(config.read_text(), source.read_text())
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.install_dir / "agent.py").read_bytes(), (ROOT / "services/node_agent/agent.py").read_bytes())
        self.assertEqual(self.unit_file.read_bytes(), (ROOT / "services/node_agent/linux/inframonitor-node-agent.service").read_bytes())
        self.assertEqual(
            (self.root / "systemctl.log").read_text().splitlines(),
            ["daemon-reload", "enable inframonitor-node-agent.service", "restart inframonitor-node-agent.service"],
        )

        config.write_text("MQTT_HOST=changed.example\n")
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(config.read_text(), "MQTT_HOST=changed.example\n")
        result = self.run_installer("--config", str(source))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(config.read_text(), "MQTT_HOST=changed.example\n")

    def test_default_configuration_and_dependency_failure(self) -> None:
        result = self.run_installer(FAIL_PIP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            (self.config_dir / "node-agent.env").read_bytes(),
            (ROOT / "services/node_agent/linux/node-agent.env").read_bytes(),
        )
        self.assertFalse(self.unit_file.exists())
        self.assertFalse((self.root / "systemctl.log").exists())

    def test_missing_config_does_not_install(self) -> None:
        result = self.run_installer("--config", str(self.root / "missing"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Configuration file not found", result.stderr)
        self.assertFalse(self.install_dir.exists())

    def test_empty_config_argument_is_rejected(self) -> None:
        result = self.run_installer("--config", "")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Usage:", result.stderr)
        self.assertFalse(self.install_dir.exists())


if __name__ == "__main__":
    unittest.main()
