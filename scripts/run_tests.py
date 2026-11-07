#!/usr/bin/env python3
"""Run the whole test suite, one interpreter per test file.

``pytest tests`` cannot run every file in one process. Several older files
install a stub ``homeassistant`` into ``sys.modules`` (or call ``sys.exit`` at
import, as plain scripts), and that cannot share a process with the real Home
Assistant the test harness (``pytest-homeassistant``) loads for the files that
use the ``hass`` fixture. So each file runs the way it was written to run:

* ``SCRIPTS``: plain scripts; the exit status is the result.
* ``STUBBED``: pytest files that stub ``homeassistant``; the harness plugin is
  switched off for them (its fixtures would run against the stub and fail).
* every other file: pytest with the real harness.

Usage::

    python scripts/run_tests.py                       # everything
    python scripts/run_tests.py tests/test_ha_compat.py   # chosen files

The exit status is non-zero if any file failed, including a pytest file in which
no test was collected.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"

SCRIPTS = frozenset(
    {
        "test_base_load.py",
        "test_feed_in_switch.py",
        "test_grid_sign.py",
        "test_registry.py",
        "test_stream_extra.py",
    }
)
STUBBED = frozenset(
    {
        "test_cloud_ble_ownership.py",
        "test_coordinator_staleness.py",
    }
)
# `pytest-homeassistant` registers its plugin as `pytest_homeassistant`; the
# `pytest-homeassistant-custom-component` it replaces (Home Assistant before
# 2026.11) registers it as `homeassistant`. Naming a plugin that is not
# installed is harmless, so one list covers both.
HARNESS_OFF = ("-p", "no:homeassistant", "-p", "no:pytest_homeassistant")

TIMEOUT_SECONDS = 600
SHOWN_LINES = 60


def command_for(path: Path) -> list[str]:
    """The command that runs one test file the way it is meant to run."""
    if path.name in SCRIPTS:
        return [sys.executable, str(path)]
    command = [sys.executable, "-m", "pytest", str(path), "-q", "-p", "no:cacheprovider"]
    if path.name in STUBBED:
        command.extend(HARNESS_OFF)
    return command


def run_file(path: Path) -> tuple[bool, str]:
    """Run one file; return (passed, its combined output)."""
    try:
        done = subprocess.run(
            command_for(path),
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {TIMEOUT_SECONDS} s"
    return done.returncode == 0, done.stdout + done.stderr


def main(argv: list[str]) -> int:
    files = [Path(arg).resolve() for arg in argv] or sorted(TESTS.glob("test_*.py"))
    failed: list[Path] = []
    for path in files:
        started = time.monotonic()
        passed, output = run_file(path)
        seconds = time.monotonic() - started
        name = path.relative_to(ROOT)
        print(f"{'PASS' if passed else 'FAIL'}  {name}  ({seconds:.1f} s)", flush=True)
        if not passed:
            failed.append(name)
            lines = output.rstrip().splitlines()
            print("\n".join(f"    {line}" for line in lines[-SHOWN_LINES:]), flush=True)
    print(f"\n{len(files) - len(failed)} of {len(files)} test files passed")
    for name in failed:
        print(f"  failed: {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
