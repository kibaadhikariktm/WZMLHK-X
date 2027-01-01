"""Exercise startup and update transactions using local Git and offline packages."""
import os
import fcntl
import json
import shutil
import socket
import time
import urllib.error
import urllib.request
import sys
from unittest.mock import patch
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import runtime_update as updater


class RestartUpdatePolicy(unittest.TestCase):
    def launch(self, args=(), *, dyno=True, opt_in=None, updater_exit=0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = root / "calls.txt"
            python = root / "python"
            python.write_text(
                '#!/bin/bash\n'
                'printf "%s\\n" "$*" >> "$TEST_CALLS"\n'
                'if [[ "$1" == "update.py" ]]; then exit "$TEST_UPDATE_EXIT"; fi\n'
                'printf "update=%s\\n" "${WZ_RESTART_UPDATE:-none}"\n'
                'exit 0\n'
            )
            python.chmod(0o755)
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "TEST_CALLS": str(calls), "TEST_UPDATE_EXIT": str(updater_exit)}
            env.pop("DYNO", None)
            env.pop("PORT", None)
            env.pop("WZ_RUNTIME_UPDATES", None)
            if dyno:
                env["DYNO"] = "web.1"
            if opt_in is not None:
                env["WZ_RUNTIME_UPDATES"] = opt_in
            result = subprocess.run(["bash", str(ROOT/"start.sh"), *args],
                                    cwd=root, env=env, capture_output=True,
                                    text=True, timeout=5)
            return result, calls.read_text().splitlines()

    def test_heroku_boot_checks_updates_by_default(self):
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["update.py", "-m bot"])
        self.assertIn("Startup: checking configured update policy", result.stdout)

    def test_manual_restart_runs_updater_without_setting(self):
        result, calls = self.launch(["--manual-restart"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["update.py", "-m bot"])
        self.assertIn("Manual bot restart", result.stdout)

    def test_legacy_environment_variable_is_ignored(self):
        _, calls = self.launch(["--manual-restart"], opt_in="0")
        self.assertEqual(calls, ["update.py", "-m bot"])

    def test_old_environment_override_cannot_bypass_disabled_setting(self):
        for manual in ([], ["--manual-restart"]):
            result, calls = self.launch(manual, opt_in="1", updater_exit=updater.DISABLED)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(calls, ["update.py", "-m bot"])
            self.assertIn("update=disabled", result.stdout)

    def test_non_heroku_startup_unchanged(self):
        _, calls = self.launch(dyno=False)
        self.assertEqual(calls, ["update.py", "-m bot"])

    def test_manual_flag_does_not_carry_to_next_boot(self):
        _, manual = self.launch(["--manual-restart"])
        _, automatic = self.launch()
        self.assertEqual(manual, ["update.py", "-m bot"])
        self.assertEqual(automatic, ["update.py", "-m bot"])

    def test_recoverable_update_error_restarts_previous_release(self):
        result, calls = self.launch(["--manual-restart"], updater_exit=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["update.py", "-m bot"])
        self.assertIn("restarting the previous release", result.stdout)
        self.assertIn("update=failed", result.stdout)

    def test_failed_updater_retains_existing_fail_closed_behavior(self):
        result, calls = self.launch(["--manual-restart"], updater_exit=23)
        self.assertEqual(result.returncode, 23)
        self.assertEqual(calls, ["update.py"])


class StartupPortTests(unittest.TestCase):
    def test_port_serves_maintenance_then_is_released_to_bot(self):
        # Real TCP server and start.sh. Slow updater emulates a package install.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copy(ROOT / "startup_update_port.py", root)
            (root / "update.py").write_text(
                "from pathlib import Path\nimport time\n"
                "while not Path('continue').exists(): time.sleep(0.05)\n"
                "raise SystemExit(11)\n")
            (root / "bot").mkdir()
            (root / "bot/__main__.py").write_text(
                "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
                "import os\n"
                "with HTTPServer(('0.0.0.0', int(os.environ['PORT'])), BaseHTTPRequestHandler):\n"
                "    print('BOT PORT ACQUIRED', flush=True)\n")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = {**os.environ, "DYNO": "web.1", "PORT": str(port)}
            proc = subprocess.Popen(["bash", str(ROOT / "start.sh")], cwd=root, env=env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 503)
                        self.assertEqual(exc.headers["Retry-After"], "10")
                        self.assertIn(b"Bot is starting", exc.read())
                        break
                    except urllib.error.URLError:
                        if time.monotonic() > deadline:
                            self.fail("Maintenance server did not bind")
                        time.sleep(0.05)
                    else:
                        self.fail("Maintenance endpoint incorrectly reported success")
                (root / "continue").touch()
                stdout, stderr = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertIn("BOT PORT ACQUIRED", stdout)
            finally:
                if proc.poll() is None:
                    (root / "continue").touch()
                    proc.communicate(timeout=10)


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        parent = Path(self.directory.name)
        self.live = parent / "live"
        self.remote = parent / "remote"
        for root, branch in ((self.live, "previous"), (self.remote, "candidate")):
            root.mkdir()
            self.git(root, "init", "-q", "-b", branch)
            self.git(root, "config", "user.name", "Test")
            self.git(root, "config", "user.email", "test@example.invalid")
            self.write(root, "start.sh", "#!/bin/bash\n")
            self.write(root, "update.py", "pass\n")
            self.write(root, "requirements.txt", "")
            self.write(root, "bot/__init__.py", "")
            self.write(root, "bot/__main__.py", f"version = {branch!r}\n")
            self.write(root, "config.py", f"# {branch} config\n")
            self.write(root, ".restartmsg", f"{branch} marker\n")
            if root == self.live:
                self.write(root, "bot/retired.py", "pass")
            self.commit(root)
        self.previous = self.git(self.live, "rev-parse", "HEAD")
        self.write(self.live, "config.py", "# local deployment config\n")
        self.write(self.live, "downloads/.auto-cycle/payload", "durable")
        self.write(self.live, ".restartmsg.tmp", "pending")
        self.write(self.live, ".runtime-update/active-env", "env-old\n")
        self.write(self.live, ".runtime-update/env-old/bin/python", "old environment")
        self.write(self.live, "bot/__pycache__/__main__.cpython-312.pyc", "stale bytecode")

    @staticmethod
    def write(root, name, text):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    @staticmethod
    def git(root, *args):
        return subprocess.run(["git", *args], cwd=root, check=True,
                              capture_output=True, text=True, timeout=10).stdout.strip()

    def commit(self, root):
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", "test update")

    def apply(self, branch="candidate", packages=False, mongo=True):
        return updater.update_release(self.live, str(self.remote), branch, packages, mongo)

    def outcome(self):
        return json.loads((self.live / updater.STATE / "result.json").read_text())

    def assert_previous(self):
        self.assertEqual(self.git(self.live, "rev-parse", "HEAD"), self.previous)
        self.assertEqual(self.git(self.live, "branch", "--show-current"), "previous")
        self.assertEqual((self.live / "bot/__main__.py").read_text(), "version = 'previous'\n")
        self.assertTrue((self.live / "bot/retired.py").exists())
        self.assertEqual((self.live / "config.py").read_text(), "# local deployment config\n")
        self.assertEqual((self.live / ".runtime-update/active-env").read_text(), "env-old\n")
        self.assertEqual((self.live / ".runtime-update/env-old/bin/python").read_text(), "old environment")
        self.assertEqual((self.live / "downloads/.auto-cycle/payload").read_text(), "durable")
        self.assertEqual((self.live / ".restartmsg").read_text(), "previous marker\n")
        self.assertFalse((self.live / ".runtime-update/pending.json").exists())

    def test_success_removes_retired_source_preserves_config_and_markers(self):
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.git(self.live, "branch", "--show-current"), "candidate")
        self.assertEqual(self.git(self.live, "rev-parse", "HEAD"),
                         self.git(self.remote, "rev-parse", "HEAD"))
        self.assertFalse((self.live / "bot/retired.py").exists())
        self.assertEqual((self.live / "config.py").read_text(), "# local deployment config\n")
        self.assertEqual((self.live / ".restartmsg").read_text(), "previous marker\n")
        self.assertEqual((self.live / ".restartmsg.tmp").read_text(), "pending")
        self.assertEqual((self.live / "downloads/.auto-cycle/payload").read_text(), "durable")
        self.assertEqual(self.outcome()["git"], "applied")
        self.assertEqual(self.outcome()["packages"], "skipped")
        self.assertFalse((self.live / "bot/__pycache__/__main__.cpython-312.pyc").exists())

    def test_first_update_without_git_metadata(self):
        shutil.rmtree(self.live / ".git")
        self.assertEqual(self.apply(), 0)
        self.assertEqual(self.git(self.live, "branch", "--show-current"), "candidate")
        self.assertFalse((self.live / "bot/retired.py").exists())
        self.assertEqual((self.live / "config.py").read_text(), "# local deployment config\n")
        self.assertEqual((self.live / ".restartmsg").read_text(), "previous marker\n")
        self.assertEqual((self.live / "downloads/.auto-cycle/payload").read_text(), "durable")

    def test_environment_only_and_legacy_config(self):
        (self.live / "config.py").unlink()
        self.assertEqual(self.apply(), 0)
        self.assertFalse((self.live / "config.py").exists())
        self.assertEqual(self.apply(mongo=False), 0)
        self.assertEqual((self.live / "config.py").read_text(), "# candidate config\n")

    def test_no_configured_update_retains_previous_release(self):
        self.assertEqual(updater.update_release(self.live, "", "candidate", False, True), 0)
        self.assert_previous()
        self.assertEqual(self.outcome()["status"], "skipped")

    def test_concurrent_update_is_rejected_without_touching_live_files(self):
        lock_path = self.live / updater.STATE / "lock"
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.apply(), updater.FATAL)
        self.assert_previous()

    def test_missing_branch_leaves_previous_release(self):
        self.assertEqual(self.apply("nonexistent", packages=True), updater.RECOVERABLE)
        self.assert_previous()
        self.assertEqual(self.outcome()["status"], "failed")

    def test_syntax_error_leaves_previous_release(self):
        self.write(self.remote, "bot/__main__.py", "if broken")
        self.commit(self.remote)
        self.assertEqual(self.apply(), updater.RECOVERABLE)
        self.assert_previous()
        self.assertIn("syntax", self.outcome()["reason"])

    def test_package_install_failure_never_activates_code(self):
        with patch.object(updater, "prepare_packages", side_effect=updater.UpdateError("Package installation failed")):
            self.assertEqual(self.apply(packages=True), updater.RECOVERABLE)
        self.assert_previous()
        self.assertIn("Package installation failed", self.outcome()["reason"])

    def test_real_package_install_failure_retains_old_environment(self):
        self.write(self.remote, "requirements.txt", "invalid requirement !!!\n")
        self.commit(self.remote)
        with patch.dict(os.environ, {"UV_OFFLINE": "1"}):
            self.assertEqual(self.apply(packages=True), updater.RECOVERABLE)
        self.assert_previous()
        self.assertEqual([p.name for p in (self.live / updater.STATE).glob("env-*")], ["env-old"])
        self.assertIn("Package installation", self.outcome()["reason"])

    def test_local_activation_failure_rolls_back_changes(self):
        real_replace = os.replace
        fired = False
        def fail(src, dst):
            nonlocal fired
            if Path(dst) == self.live / "start.sh" and not fired:
                fired = True
                raise OSError("simulated disk failure")
            return real_replace(src, dst)
        with patch.object(updater.os, "replace", side_effect=fail):
            self.assertEqual(self.apply(), updater.RECOVERABLE)
        self.assertTrue(fired)
        self.assert_previous()

    def test_interrupted_activation_can_be_recovered_on_next_boot(self):
        real_replace = os.replace
        fired = False
        def fail(src, dst):
            nonlocal fired
            if Path(dst) == self.live / "start.sh" and not fired:
                fired = True
                raise OSError("simulated abrupt termination")
            return real_replace(src, dst)
        # Leave the journal as if the process had died before rollback.
        with patch.object(updater, "restore", side_effect=[None, OSError("rollback interrupted")]), \
                patch.object(updater.os, "replace", side_effect=fail):
            self.assertEqual(self.apply(), updater.FATAL)
        self.assertTrue((self.live / updater.STATE / "pending.json").exists())
        subprocess.run([sys.executable, str(self.live / updater.STATE / "recover.py"), "--recover"],
                       cwd=self.live, check=True, timeout=10)
        self.assert_previous()

    def test_timeout_and_command_credentials_are_not_reported(self):
        secret = "private-repo-token"
        with patch.object(updater.subprocess, "run", side_effect=subprocess.TimeoutExpired([secret], 1)):
            with self.assertRaises(updater.UpdateError) as ctx:
                updater.command("Git fetch", ["git", secret], self.live)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("TimeoutExpired", str(ctx.exception))
        with patch.object(updater.subprocess, "run", side_effect=subprocess.CalledProcessError(
                128, ["git", secret], stderr=secret)):
            with self.assertRaises(updater.UpdateError) as ctx:
                updater.command("Git fetch", ["git", secret], self.live)
        self.assertNotIn(secret, str(ctx.exception))

    def test_package_stage_success_using_local_empty_requirements(self):
        # uv installs nothing from the network. This exercises the real venv,
        # install/check commands, and the interpreter pointer switch.
        with patch.dict(os.environ, {"UV_OFFLINE": "1"}):
            self.assertEqual(self.apply(packages=True), 0)
        state = self.live / updater.STATE
        env = state / (state / "active-env").read_text().strip()
        self.assertTrue((env / "bin/python").exists())
        subprocess.run([str(env / "bin/python"), "-c", "import sys; assert sys.prefix != sys.base_prefix"],
                       check=True, timeout=5)
        self.assertEqual(self.outcome()["packages"], "installed")
        self.assertFalse((state / "env-old").exists())
        # Simulate a later Heroku start with policy already disabled. The staged
        # interpreter must still be used for the policy check and startup.
        self.write(self.live, "bot/__main__.py",
                   "import sys; print(sys.prefix)\n")
        self.write(self.live, "update.py", "raise SystemExit(11)\n")
        with patch.dict(os.environ, {"DYNO": "web.1", "PORT": ""}):
            boot = subprocess.run(["bash", str(ROOT / "start.sh")], cwd=self.live,
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(boot.returncode, 0, boot.stderr)
        self.assertIn(str(env), boot.stdout)
        self.assertIn("Startup: checking configured update policy", boot.stdout)


if __name__ == "__main__":
    unittest.main()
