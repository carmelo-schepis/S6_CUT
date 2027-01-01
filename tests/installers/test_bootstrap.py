"""Bootstrap regressions: real Git checkouts, with Docker and HTTP stubbed.

Run with: python3 -m unittest discover -s tests/installers -v
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="s6-bootstrap-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "home with spaces"
        self.home.mkdir()
        self.source = self.base / "source"
        self.source.mkdir()
        self.git("init", "-b", "main", str(self.source))
        (self.source / "compose.yaml").write_text("services: {}\n")
        shutil.copy(ROOT / ".env.example", self.source / ".env.example")
        self.git("-C", str(self.source), "add", ".")
        self.git("-C", str(self.source), "-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "-m", "Fixture")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        # A minimal SSH-like PATH: only known prerequisites, no host Docker.
        for command in ["git", "id", "mkdir", "ls", "cp", "grep", "tail", "cut", "tr", "date", "sleep", "mktemp", "tee", "rm", "env"]:
            (self.bin / command).symlink_to(shutil.which(command))
        self.executable(self.bin / "uname", "#!/bin/sh\necho Darwin\n")
        self.executable(self.bin / "xcode-select", "#!/bin/sh\nexit 0\n")
        self.log = self.base / "calls.jsonl"
        self.executable(self.bin / "curl", self.stub("curl"))
        self.docker_dir = self.home / ".docker" / "bin"
        self.docker_dir.mkdir(parents=True)
        self.executable(self.docker_dir / "docker", self.stub("discovered-docker"))
        self.env = dict(os.environ, HOME=str(self.home), PATH=str(self.bin),
                        S6_REPO_URL=self.source.as_uri(), S6_TEST_LOG=str(self.log),
                        S6_TEST_GIT=shutil.which("git"),
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for name in ["S6_INSTALL_DIR", "S6_BRANCH", "S6_PORT", "S6_ENGINE_PORT",
                     "S6_FORCE_RECREATE", "S6_START_TIMEOUT", "COMPOSE_PROJECT_NAME", "GIT_DIR", "GIT_WORK_TREE"]:
            self.env.pop(name, None)

    def git(self, *args):
        return subprocess.run([shutil.which("git"), *args], check=True,
                              text=True, capture_output=True)

    def executable(self, path, content):
        path.write_text(content)
        path.chmod(0o755)

    def stub(self, tool):
        import sys
        return f'''#!{sys.executable}
import json, os, pathlib, subprocess, sys
web = os.environ.get('S6_PORT')
dotenv = pathlib.Path('.env')
if not web and dotenv.is_file():
    for line in dotenv.read_text().splitlines():
        key, _, value = line.partition('=')
        if key.strip() == 'S6_PORT':
            web = value.strip().strip('"').strip("'")
web = web or '127.0.0.1:8080'
with open(os.environ['S6_TEST_LOG'], 'a') as log:
    log.write(json.dumps({{'tool': {tool!r}, 'args': sys.argv[1:], 'web_binding': web}}) + '\\n')
if sys.argv[1:3] == ['compose', 'up']:
    assert pathlib.Path('compose.yaml').exists()
    assert pathlib.Path('.env').exists()
    if os.environ.get('S6_TEST_WEB_OCCUPIED') and web == '127.0.0.1:8080':
        print('failed to bind host port 127.0.0.1:8080/tcp: address already in use', file=sys.stderr)
        sys.exit(1)
if sys.argv[1:] == ['compose', 'ps', '-q', '--status', 'running', 'engine']:
    print('engine-container')
if sys.argv[1:] == ['compose', 'config']:
    # Like Compose: an exported name wins, then the last one in .env, with spaces allowed.
    name = 's6-cut'
    for line in dotenv.read_text().splitlines() if dotenv.is_file() else []:
        key, _, value = line.partition('=')
        if key.strip() == 'COMPOSE_PROJECT_NAME':
            name = value.strip()
    print('name: ' + (os.environ.get('COMPOSE_PROJECT_NAME') or name))
if sys.argv[1:5] == ['ps', '-a', '--filter', 'label=com.docker.compose.project'] and os.environ.get('S6_TEST_OWNERS'):
    owners = json.loads(os.environ['S6_TEST_OWNERS'])
    print('\\n'.join(name + '|' + folder for name in owners for folder in owners[name]))
if sys.argv[1:4] == ['compose', 'port', 'engine']:
    print('127.0.0.1:' + os.environ.get('S6_ENGINE_PORT', '8001'))
if sys.argv[1:4] == ['compose', 'port', 'web']:
    if web == '127.0.0.1:0':
        web = '127.0.0.1:49152'
    print(web if ':' in web else '0.0.0.0:' + web)
if sys.argv[1:3] == ['compose', 'version']:
    if os.environ.get('S6_TEST_COMPOSE_MISSING'):
        sys.exit(1)
    version = os.environ.get('S6_TEST_COMPOSE_VERSION', '2.26.0')
    print('Docker Compose version v' + version)
if sys.argv[1:2] == ['version']:
    if os.environ.get('S6_TEST_ENGINE_VERSION_FAILURE'):
        sys.exit(1)
    server_version = os.environ.get('S6_TEST_ENGINE_VERSION', '29.1.3')
    if sys.argv[2:] == ['--format', '{{{{.Server.Version}}}}']:
        print(server_version)
    else:
        print('Client: Version: 30.0.0')
        print('Server: Version: ' + server_version)
if sys.argv[1:2] == ['run']:
    args = sys.argv[1:]
    mount = args[args.index('--mount') + 1]
    source = mount.split('source=', 1)[1].split(',target=', 1)[0]
    image_index = next(i for i, arg in enumerate(args) if arg.startswith('alpine/git:'))
    result = subprocess.run([os.environ['S6_TEST_GIT'], *args[image_index + 1:]], cwd=source)
    sys.exit(result.returncode)
'''

    def run_installer(self):
        return subprocess.run(["/bin/bash"], input=(ROOT / "install.sh").read_text(),
                              text=True, capture_output=True, env=self.env,
                              cwd=self.home, timeout=120)

    def install(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("S6_cut is running", result.stdout)
        return result

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def use_linux(self):
        self.executable(self.bin / "uname", "#!/bin/sh\necho Linux\n")
        self.executable(self.bin / "docker", self.stub("linux-docker"))

    def assert_engine_preflight_rejected(self, diagnostic):
        first_call = len(self.calls()) if self.log.exists() else 0
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("28.0.0", result.stderr)
        self.assertIn(diagnostic, result.stderr)
        self.assertEqual([call["args"] for call in self.calls()[first_call:]],
                         [["info"], ["version", "--format", "{{.Server.Version}}"]])

    def test_linux_docker_engine_rejects_old_daemon_and_minimum_prerelease(self):
        self.use_linux()
        self.env["S6_PORT"] = "18080"
        for version in ["27.5.1", "28.0.0-rc.1"]:
            with self.subTest(version=version):
                self.env["S6_TEST_ENGINE_VERSION"] = version
                self.assert_engine_preflight_rejected(version)
                self.assertFalse((self.home / "s6_cut").exists())

    def test_linux_docker_engine_rejects_unverifiable_daemon(self):
        self.use_linux()
        for version in ["", "Docker version 28.0.0", "28.0", "28.0.0\n29.0.0"]:
            with self.subTest(version=version):
                self.env["S6_TEST_ENGINE_VERSION"] = version
                self.assert_engine_preflight_rejected("Could not verify")
                self.assertFalse((self.home / "s6_cut").exists())
        self.env["S6_TEST_ENGINE_VERSION_FAILURE"] = "1"
        self.assert_engine_preflight_rejected("Could not verify")
        self.assertFalse((self.home / "s6_cut").exists())

    def test_linux_docker_engine_accepts_supported_stable_versions(self):
        self.use_linux()
        for version in ["28.0.0", "28.0.0-0ubuntu1~24.04.1", "29.1.3+dfsg1"]:
            with self.subTest(version=version):
                self.env["S6_TEST_ENGINE_VERSION"] = version
                self.assertIn("Frontend: http://127.0.0.1:8080", self.install().stdout)

    def test_linux_docker_engine_rejected_update_preserves_checkout_configuration_and_data(self):
        self.use_linux()
        self.install()
        target = self.home / "s6_cut"
        head = self.git("-C", str(target), "rev-parse", "HEAD").stdout
        marker = target / "data" / "project"
        marker.parent.mkdir()
        marker.write_text("keep project")
        config = target / ".env"
        config.write_text("S6_PORT=8080\nCUSTOM=preserve\n")
        self.git("-C", str(self.source), "-c", "user.name=Test", "-c",
                 "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "Update")
        self.env["S6_TEST_ENGINE_VERSION"] = "27.5.1"
        self.assert_engine_preflight_rejected("27.5.1")
        self.assertEqual(self.git("-C", str(target), "rev-parse", "HEAD", "origin/main").stdout,
                         head + head)
        self.assertEqual(config.read_text(), "S6_PORT=8080\nCUSTOM=preserve\n")
        self.assertEqual(marker.read_text(), "keep project")

    def test_mac_minimal_path_fresh_install_and_update_preserve_data(self):
        result = self.install()
        self.assertIn("Frontend: http://127.0.0.1:8080", result.stdout)
        starts = [call for call in self.calls() if call["args"][:2] == ["compose", "up"]]
        self.assertEqual([call["web_binding"] for call in starts], ["127.0.0.1:8080"])
        target = self.home / "s6_cut"
        self.assertEqual(self.git("-C", str(target), "branch", "--show-current").stdout.strip(), "main")
        (target / ".env").write_text("S6_PORT=8080\nCUSTOM=preserve\n")
        (target / "data").mkdir()
        (target / "data" / "project").write_text("preserve this project")
        result = self.install()
        self.assertNotIn("Could not fast-forward", result.stdout)
        self.assertEqual((target / ".env").read_text(), "S6_PORT=8080\nCUSTOM=preserve\n")
        self.assertEqual((target / "data" / "project").read_text(), "preserve this project")
        self.assertTrue(any(c["tool"] == "discovered-docker" for c in self.calls()))
        self.assertFalse(any(c["args"][:1] == ["version"] for c in self.calls()))

    def test_existing_docker_on_path_keeps_precedence(self):
        self.executable(self.bin / "docker", self.stub("path-docker"))
        self.install()
        tools = {c["tool"] for c in self.calls()}
        self.assertIn("path-docker", tools)
        self.assertNotIn("discovered-docker", tools)

    def test_missing_compose_reports_v2_requirement(self):
        self.env["S6_TEST_COMPOSE_MISSING"] = "1"
        result = subprocess.run(["/bin/bash"], input=(ROOT / "install.sh").read_text(),
                                text=True, capture_output=True, env=self.env,
                                cwd=self.home, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker Compose 2.3 or newer is required but the 'docker compose' command is missing",
                      result.stdout + result.stderr)

    def test_compose_2_2_3_is_rejected_with_detected_and_minimum_versions(self):
        self.env["S6_TEST_COMPOSE_VERSION"] = "2.2.3"
        result = subprocess.run(["/bin/bash"], input=(ROOT / "install.sh").read_text(),
                                text=True, capture_output=True, env=self.env,
                                cwd=self.home, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker Compose 2.2.3 is installed, but version 2.3 or newer is required",
                      result.stdout + result.stderr)

    def test_compose_2_3_and_2_25_are_accepted(self):
        for version in ["2.3", "2.25.0"]:
            with self.subTest(version=version):
                self.env["S6_TEST_COMPOSE_VERSION"] = version
                self.install()

    def test_compose_225_is_accepted(self):
        self.env["S6_TEST_COMPOSE_VERSION"] = "Docker Compose version v2.25.0"
        self.install()

    def test_exported_compose_ports_control_readiness_and_summary(self):
        self.env.update(S6_PORT="18080", S6_ENGINE_PORT="18001")
        result = self.install()
        requests = [c["args"] for c in self.calls() if c["tool"] == "curl"]
        self.assertTrue(requests)
        self.assertTrue(all("http://127.0.0.1:18080/api/health" in args for args in requests))
        self.assertIn("Frontend: http://127.0.0.1:18080", result.stdout)
        self.assertIn("Backend:  http://localhost:18001", result.stdout)

    def test_explicit_interface_controls_readiness_and_summary(self):
        self.env["S6_PORT"] = "192.0.2.5:18080"
        result = self.install()
        requests = [call["args"] for call in self.calls() if call["tool"] == "curl"]
        self.assertTrue(requests)
        self.assertTrue(all("http://192.0.2.5:18080/api/health" in args for args in requests))
        self.assertIn("Frontend: http://192.0.2.5:18080", result.stdout)

    def test_occupied_default_retries_and_persists_loopback_binding(self):
        self.env["S6_TEST_WEB_OCCUPIED"] = "1"
        result = self.install()
        self.assertIn("Frontend: http://127.0.0.1:49152", result.stdout)
        starts = [call for call in self.calls() if call["args"][:2] == ["compose", "up"]]
        self.assertEqual([call["web_binding"] for call in starts], ["127.0.0.1:8080", "127.0.0.1:0", "127.0.0.1:49152"])
        self.assertTrue(all("--no-build" in call["args"] for call in starts[1:]))
        requests = [call["args"] for call in self.calls() if call["tool"] == "curl"]
        self.assertTrue(requests)
        self.assertTrue(all("http://127.0.0.1:49152/api/health" in args for args in requests))
        config = (self.home / "s6_cut" / ".env").read_text()
        self.assertIn("S6_PORT=127.0.0.1:49152", config)
        self.assertIn("Frontend: http://127.0.0.1:49152", self.install().stdout)

    def test_second_folder_does_not_replace_another_installation(self):
        self.env["S6_TEST_OWNERS"] = json.dumps({"s6-cut": ["", "/srv/live copy/s6_cut"]})
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("from /srv/live copy/s6_cut", result.stderr)
        self.assertIn("S6_INSTALL_DIR=/srv/live\\ copy/s6_cut bash", result.stderr)
        self.assertIn("COMPOSE_PROJECT_NAME=s6-cut-2 ", result.stderr)
        self.assertFalse((self.home / "s6_cut").exists())
        self.assertFalse([c for c in self.calls() if c["args"][:2] == ["compose", "up"]])

        # The suggested name installs beside it, and later runs keep that name.
        self.env["COMPOSE_PROJECT_NAME"] = "s6-cut-2"
        self.install()
        config = self.home / "s6_cut" / ".env"
        self.assertEqual(config.read_text().count("COMPOSE_PROJECT_NAME=s6-cut-2\n"), 1)
        self.install()
        self.assertEqual(config.read_text().count("COMPOSE_PROJECT_NAME="), 1)
        del self.env["COMPOSE_PROJECT_NAME"]
        self.install()

    def assert_blocked(self, message):
        before = len(self.calls())
        config = (self.home / "s6_cut" / ".env").read_text()
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertEqual((self.home / "s6_cut" / ".env").read_text(), config)
        self.assertFalse([c for c in self.calls()[before:] if c["args"][:2] == ["compose", "up"]])

    def test_saved_name_is_read_the_way_compose_reads_it(self):
        self.install()
        with (self.home / "s6_cut" / ".env").open("a") as config:
            config.write("COMPOSE_PROJECT_NAME = s6-cut-2\n")
        self.env["S6_TEST_OWNERS"] = json.dumps({"s6-cut-2": ["/srv/other"]})
        self.assert_blocked("project name 's6-cut-2', from /srv/other")

    def test_new_name_replaces_the_one_in_a_copied_folder(self):
        self.install()
        with (self.home / "s6_cut" / ".env").open("a") as config:
            config.write("COMPOSE_PROJECT_NAME=original\n")
        self.env["S6_TEST_OWNERS"] = json.dumps({"original": ["/srv/original"]})
        self.env["COMPOSE_PROJECT_NAME"] = "copy"
        self.install()
        del self.env["COMPOSE_PROJECT_NAME"]
        self.install()

    def test_one_folder_cannot_run_under_two_names(self):
        self.install()
        self.env["S6_TEST_OWNERS"] = json.dumps({"s6-cut": [str(self.home / "s6_cut")]})
        self.env["COMPOSE_PROJECT_NAME"] = "s6-cut-2"
        self.assert_blocked("also set S6_INSTALL_DIR to a new folder")
        # The same must hold when the name was edited in .env.
        del self.env["COMPOSE_PROJECT_NAME"]
        with (self.home / "s6_cut" / ".env").open("a") as config:
            config.write("COMPOSE_PROJECT_NAME=renamed\n")
        self.assert_blocked("already uses the Docker project name 's6-cut'")

    def test_update_accepts_its_own_containers_through_a_symlink(self):
        self.install()
        link = self.base / "link"
        link.symlink_to(self.home / "s6_cut")
        for owner in (self.home / "s6_cut", link):
            with self.subTest(owner=owner):
                self.env["S6_TEST_OWNERS"] = json.dumps({"s6-cut": [str(owner)]})
                self.install()
        self.assertNotIn("COMPOSE_PROJECT_NAME", (self.home / "s6_cut" / ".env").read_text())

    def test_invalid_project_name_is_rejected_before_download(self):
        self.env["COMPOSE_PROJECT_NAME"] = "S6 Cut"
        result = self.run_installer()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("COMPOSE_PROJECT_NAME 'S6 Cut' is not valid", result.stderr)
        self.assertFalse((self.home / "s6_cut").exists())

    def test_default_project_matches_compose_file(self):
        self.assertIn("\nname: s6-cut\n", (ROOT / "compose.yaml").read_text())

    def test_missing_git_downloads_and_updates_using_docker(self):
        (self.bin / "git").unlink()
        self.install()
        target = self.home / "s6_cut"
        (target / ".env").write_text("S6_PORT=8080\nCUSTOM=preserve\n")
        (target / "data").mkdir()
        (target / "data" / "project").write_text("preserve this project")
        self.install()
        commands = [c["args"] for c in self.calls() if c["args"][:1] == ["run"]]
        for operation in ["clone", "fetch", "pull"]:
            self.assertTrue(any(operation in args for args in commands), operation)
        self.assertEqual((target / ".env").read_text(), "S6_PORT=8080\nCUSTOM=preserve\n")
        self.assertEqual((target / "data" / "project").read_text(), "preserve this project")

    def test_mac_without_developer_tools_uses_docker_git(self):
        self.executable(self.bin / "xcode-select", "#!/bin/sh\nexit 1\n")
        self.install()
        self.assertTrue(any(c["args"][:1] == ["run"] for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
