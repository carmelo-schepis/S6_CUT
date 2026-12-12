"""Installer regression: read_env must trim .env whitespace for default-port detection."""
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = (ROOT / "install.sh").read_text()


def definitions(*names):
    return "\n".join(
        re.search(r"^" + name + r"\(\)\s*\{.*?^\}", INSTALLER, re.M | re.S)[0]
        for name in names
    )


class ReadEnvTrimTests(unittest.TestCase):
    def read_port_default(self, dotenv_line: str) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".env").write_text(dotenv_line + "\n")
            shell = "\n".join([
                "set -Eeuo pipefail",
                'DEFAULT_WEB_BINDING=127.0.0.1:8080',
                definitions("read_env"),
                f'cd "{tmp}"',
                'value="$(read_env S6_PORT "$DEFAULT_WEB_BINDING")"',
                'web_default=false',
                '[[ -z "${S6_PORT+x}" && "$value" == "$DEFAULT_WEB_BINDING" ]] && web_default=true',
                'printf "%s\\n%s" "$value" "$web_default"',
            ])
            env = {k: v for k, v in os.environ.items() if k != "S6_PORT"}
            proc = subprocess.run(["bash", "-c", shell], env=env, capture_output=True, text=True, check=True)
            value, web_default = proc.stdout.strip().splitlines()
            return value, web_default

    def test_leading_whitespace_still_counts_as_default_web_binding(self):
        value, web_default = self.read_port_default("S6_PORT= 127.0.0.1:8080")
        self.assertEqual(value, "127.0.0.1:8080")
        self.assertEqual(web_default, "true")

    def test_trailing_whitespace_still_counts_as_default_web_binding(self):
        value, web_default = self.read_port_default("S6_PORT=127.0.0.1:8080 ")
        self.assertEqual(value, "127.0.0.1:8080")
        self.assertEqual(web_default, "true")

    def test_inline_comment_does_not_pollute_port_or_default_detection(self):
        value, web_default = self.read_port_default("S6_PORT=127.0.0.1:8080  # published web UI")
        self.assertEqual(value, "127.0.0.1:8080")
        self.assertEqual(web_default, "true")


if __name__ == "__main__":
    unittest.main()