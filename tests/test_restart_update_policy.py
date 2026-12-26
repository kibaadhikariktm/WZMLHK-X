"""Exercise the actual shell entrypoint without network or real updater."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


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
                'exit 0\n'
            )
            python.chmod(0o755)
            env = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                   "TEST_CALLS": str(calls), "TEST_UPDATE_EXIT": str(updater_exit)}
            env.pop("DYNO", None)
            env.pop("WZ_RUNTIME_UPDATES", None)
            if dyno:
                env["DYNO"] = "web.1"
            if opt_in is not None:
                env["WZ_RUNTIME_UPDATES"] = opt_in
            result = subprocess.run(["bash", str(ROOT/"start.sh"), *args],
                                    cwd=root, env=env, capture_output=True,
                                    text=True, timeout=5)
            return result, calls.read_text().splitlines()

    def test_automatic_heroku_boot_skips_updates(self):
        result, calls = self.launch()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["-m bot"])
        self.assertIn("runtime updates disabled", result.stdout)

    def test_manual_restart_runs_updater_without_setting(self):
        result, calls = self.launch(["--manual-restart"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["update.py", "-m bot"])
        self.assertIn("Manual bot restart", result.stdout)

    def test_explicit_zero_still_allows_manual_update(self):
        _, calls = self.launch(["--manual-restart"], opt_in="0")
        self.assertEqual(calls, ["update.py", "-m bot"])

    def test_old_environment_override_cannot_enable_automatic_updates(self):
        _, calls = self.launch(opt_in="1")
        self.assertEqual(calls, ["-m bot"])

    def test_non_heroku_startup_unchanged(self):
        _, calls = self.launch(dyno=False)
        self.assertEqual(calls, ["update.py", "-m bot"])

    def test_manual_flag_does_not_carry_to_next_boot(self):
        _, manual = self.launch(["--manual-restart"])
        _, automatic = self.launch()
        self.assertEqual(manual, ["update.py", "-m bot"])
        self.assertEqual(automatic, ["-m bot"])

    def test_failed_updater_retains_existing_fail_closed_behavior(self):
        result, calls = self.launch(["--manual-restart"], updater_exit=23)
        self.assertEqual(result.returncode, 23)
        self.assertEqual(calls, ["update.py"])


if __name__ == "__main__":
    unittest.main()
