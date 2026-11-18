"""Container startup applies upgrade steps without blocking the app."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Stand-in for python/gunicorn/supervisord: logs its command line, and fails
# when that line contains $FAIL_COMMAND.
STUB = """#!/bin/sh
printf "%s %s\\n" "${0##*/}" "$*" >> "$COMMAND_LOG"
case "$*" in *"${FAIL_COMMAND:-never-fails}"*) exit 1 ;; esac
"""

SERVERS = {"all": "supervisord", "web": "gunicorn"}


def _start(tmp_path: Path, mode: str, fail_command: str = "") -> list[str]:
    """Run the entrypoint with stubbed programs; return the commands it ran."""
    commands = tmp_path / "bin"
    commands.mkdir()
    for name in ["python", "gunicorn", "supervisord"]:
        executable = commands / name
        executable.write_text(STUB)
        executable.chmod(0o755)
    log = tmp_path / "commands.log"
    env = os.environ.copy()
    env["PATH"] = f"{commands}:{env['PATH']}"
    env["COMMAND_LOG"] = str(log)
    env["FAIL_COMMAND"] = fail_command
    result = subprocess.run(
        ["bash", str(ROOT / "docker/docker-entrypoint.sh"), mode],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return [
        line
        for line in log.read_text().splitlines()
        if line.startswith(("python manage.py", "gunicorn", "supervisord"))
    ]


def _index(commands: list[str], prefix: str) -> int:
    return next(i for i, line in enumerate(commands) if line.startswith(prefix))


@pytest.mark.parametrize("mode", SERVERS)
def test_rescans_for_changed_rules_after_syncing_systems(tmp_path, mode):
    commands = _start(tmp_path, mode)

    sync = _index(commands, "python manage.py sync_systems")
    rescan = _index(commands, "python manage.py rescan_if_rules_changed")
    server = _index(commands, SERVERS[mode])
    assert sync < rescan < server


@pytest.mark.parametrize("mode", SERVERS)
def test_failed_rules_check_does_not_block_startup(tmp_path, mode):
    commands = _start(tmp_path, mode, fail_command="rescan_if_rules_changed")

    rescan = _index(commands, "python manage.py rescan_if_rules_changed")
    assert _index(commands, SERVERS[mode]) > rescan
