"""Keep fake bot modules out of the main test runner's import cache."""
import subprocess
import sys
import unittest
from pathlib import Path

CASES = Path(__file__).with_name("auto_cycle_cases.py")


def test_auto_cycle():
    subprocess.run([sys.executable, str(CASES)], check=True)


if __name__ == "__main__":
    sys.exit(subprocess.call([sys.executable, str(CASES)]))
