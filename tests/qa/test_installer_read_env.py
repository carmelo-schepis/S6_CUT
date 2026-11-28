"""Installer read_env regressions for annotated .env values."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


SOURCE = (Path(__file__).resolve().parents[2] / "install.sh").read_text()
READ_ENV = re.search(r"^read_env\(\)\s*\{.*?^\}", SOURCE, re.M | re.S)[0]


class InstallerReadEnvTests(unittest.TestCase):
    def read(self, dotenv: str, *, export: dict[str, str] | None = None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text(dotenv)
            shell = "\n".join([
                "set -Eeuo pipefail",
                READ_ENV,
                'printf "%s\\n" "$(read_env S6_PORT "127.0.0.1:8080")"',
                'printf "%s\\n" "$(read_env S6_ENGINE_PORT 8001)"',
            ])
            env = dict(os.environ)
            if export:
                env.update(export)
            proc = subprocess.run(["bash", "-c", shell], cwd=root, env=env,
                                  capture_output=True, text=True, timeout=5)
            lines = [line for line in proc.stdout.splitlines() if line]
            return proc, lines

    def test_dotenv_inline_comments_are_stripped(self):
        proc, lines = self.read("S6_PORT=127.0.0.1:18080  # front door\n"
                                 "S6_ENGINE_PORT=18001\t# engine api\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lines, ["127.0.0.1:18080", "18001"])

    def test_exported_values_still_win_over_dotenv(self):
        proc, lines = self.read("S6_PORT=127.0.0.1:18080  # ignored when exported\n",
                                export={"S6_PORT": "192.0.2.5:9090"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lines[0], "192.0.2.5:9090")

    def test_blank_dotenv_value_falls_back_to_default(self):
        proc, lines = self.read("S6_PORT=   # use default loopback binding\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(lines[0], "127.0.0.1:8080")


if __name__ == "__main__":
    unittest.main()