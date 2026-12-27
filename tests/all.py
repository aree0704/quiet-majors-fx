"""Parallel offline suite. Keep the four seed ranges disjoint and reproducible."""

import subprocess
import sys
import time


def main():
    started = time.monotonic()
    groups = ["tests.test_policy", "tests.test_contract"]
    groups.extend("tests.test_recovery." + name for name in
                  ("BoundaryTests", "RecoveryTests", "RaceTests", "CrashTests.test_first",
                   "CrashTests.test_replace", "CrashTests.test_close"))
    groups.extend(f"tests.test_weeks.Weeks.test_group{i}" for i in range(4))
    workers = [subprocess.Popen([sys.executable, "-B", "-m", "unittest", group]) for group in groups]
    codes = [worker.wait() for worker in workers]
    print(f"Suite elapsed {time.monotonic() - started:.2f}s")
    return int(any(codes))


if __name__ == "__main__":
    sys.exit(main())
