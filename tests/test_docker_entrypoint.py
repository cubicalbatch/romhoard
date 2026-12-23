"""Container startup applies upgrade steps without blocking the app."""

import configparser
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace

import pytest

from romhoard import bootstrap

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


APP_HOME = "/home/romhoard"


def test_privileged_commands_get_the_runtime_users_home(tmp_path):
    """libpq finds ~/.postgresql only when HOME is romhoard's, not root's."""
    commands = tmp_path / "bin"
    commands.mkdir()
    for name in ["python", "gunicorn", "supervisord"]:
        executable = commands / name
        executable.write_text(STUB)
        executable.chmod(0o755)
    (commands / "id").write_text("#!/bin/sh\necho 0\n")
    (commands / "setpriv").write_text(
        '#!/bin/sh\nprintf "HOME=%s setpriv %s\\n" "$HOME" "$*" >> "$COMMAND_LOG"\n'
    )
    for name in ["id", "setpriv"]:
        (commands / name).chmod(0o755)
    log = tmp_path / "commands.log"
    env = os.environ.copy()
    env["PATH"] = f"{commands}:{env['PATH']}"
    env["COMMAND_LOG"] = str(log)

    result = subprocess.run(
        ["bash", str(ROOT / "docker/docker-entrypoint.sh"), "web"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    dropped = [line for line in log.read_text().splitlines() if "setpriv" in line]
    assert any("manage.py migrate" in line for line in dropped)  # run_as_app
    assert any(" gunicorn " in line for line in dropped)  # exec_as_app
    assert all(line.startswith(f"HOME={APP_HOME} setpriv ") for line in dropped)


def test_supervised_programs_run_as_romhoard_with_its_home():
    config = configparser.RawConfigParser()
    config.read(ROOT / "docker/supervisord.conf")
    programs = [name for name in config.sections() if name.startswith("program:")]

    assert programs
    for name in programs:
        assert config[name]["user"] == "romhoard", name
        assert config[name]["environment"] == f'HOME="{APP_HOME}"', name


def test_bootstrap_main_prepares_secret_then_ownership(monkeypatch):
    steps = []
    monkeypatch.setattr(
        bootstrap, "prepare_runtime_secret", lambda: steps.append("secret")
    )
    monkeypatch.setattr(
        bootstrap, "repair_runtime_ownership", lambda: steps.append("ownership")
    )

    bootstrap.main()

    assert steps == ["secret", "ownership"]


@pytest.fixture
def container(tmp_path, monkeypatch):
    """A data volume, ROM library, temp dir and log file as root would see them."""
    data = tmp_path / "data"
    files = {
        "secret": data / ".secret_key",
        "cover": data / "metadata/games/nes/1/cover.png",
        "export": data / "metadata/exports/collection.zip",
        "collection_cover": data / "metadata/collections/c/cover.png",
        "upload": tmp_path / "tmp/romhoard_uploads/5/game.nes",
        "outside": tmp_path / "outside/keep.png",
        "rom": data / "roms/nes/game.nes",
        # A scan path the user keeps on the data volume, outside the library
        "scan_path_rom": data / "more-roms/snes/game.sfc",
    }
    for path in files.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    link = data / "metadata/link"
    link.symlink_to(files["outside"].parent)
    (tmp_path / "logs").mkdir()
    log_file = tmp_path / "logs/app.log"

    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.setenv("IMAGE_STORAGE_PATH", str(data / "metadata"))
    monkeypatch.setenv("ROM_LIBRARY_ROOT", str(data / "roms"))
    monkeypatch.setenv("LOG_FILE", str(log_file))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    chowned: list[tuple[str, int, int, bool]] = []

    def record_chown(path, uid, gid, *, follow_symlinks=True):
        chowned.append((str(path), uid, gid, follow_symlinks))

    monkeypatch.setattr(os, "chown", record_chown)
    return SimpleNamespace(
        data=data, files=files, link=link, log_file=log_file, chowned=chowned
    )


def _runtime_user(monkeypatch, uid: int) -> None:
    user = SimpleNamespace(pw_uid=uid, pw_gid=4321)
    monkeypatch.setattr(bootstrap.pwd, "getpwnam", lambda name: user)


def test_repair_gives_root_written_files_to_runtime_user(container, monkeypatch):
    """Files of older root-run images become romhoard's; ROMs never change owner."""
    _runtime_user(monkeypatch, os.getuid() + 1)  # Everything is foreign-owned

    bootstrap.repair_runtime_ownership()

    chowned = {path for path, *_ in container.chowned}
    files = container.files
    for name in ["cover", "export", "collection_cover", "upload"]:
        assert str(files[name]) in chowned, name
    assert str(files["cover"].parent) in chowned
    assert str(container.log_file) in chowned
    assert container.log_file.exists()
    assert str(container.link) in chowned
    # The ROM library and any other folder of the data volume (a scan path
    # bootstrap cannot know about) are never walked; the key and the data
    # directory itself are prepare_runtime_secret()'s.
    assert not any(path.startswith(str(container.data / "roms")) for path in chowned)
    assert not any(
        path.startswith(str(container.data / "more-roms")) for path in chowned
    )
    assert str(files["secret"]) not in chowned
    assert str(container.data) not in chowned
    assert not any(path.startswith(str(files["outside"].parent)) for path in chowned)
    assert {(uid, gid) for _, uid, gid, _ in container.chowned} == {
        (os.getuid() + 1, 4321)
    }
    assert not any(follow for *_, follow in container.chowned)


def _foreign_owned(monkeypatch, paths: set[str]) -> None:
    """Make bootstrap see the given paths as owned by root (uid 0)."""
    real_lstat, real_scandir = os.lstat, os.scandir

    def owner_fixed(result: os.stat_result, path: str) -> os.stat_result:
        values = list(result)
        values[4] = 0 if str(path) in paths else os.getuid()
        return os.stat_result(values)

    class Entry:
        def __init__(self, entry):
            self._entry, self.path, self.name = entry, entry.path, entry.name

        def stat(self, follow_symlinks=True):
            return owner_fixed(self._entry.stat(follow_symlinks=follow_symlinks), self.path)

    class Scandir:
        def __init__(self, path):
            self._entries = real_scandir(path)

        def __enter__(self):
            return (Entry(entry) for entry in self._entries)

        def __exit__(self, *exc):
            self._entries.close()

    monkeypatch.setattr(os, "lstat", lambda path: owner_fixed(real_lstat(path), path))
    monkeypatch.setattr(os, "scandir", Scandir)


def test_first_start_repairs_root_owned_files_at_any_depth(container, monkeypatch):
    """R1-2: an old root-run worker left a deep file root-owned while the
    folders near the top are fine; the first start still finds it."""
    _runtime_user(monkeypatch, os.getuid())
    deep = container.files["cover"]
    _foreign_owned(monkeypatch, {str(deep), str(deep.parent)})

    bootstrap.repair_runtime_ownership()

    assert sorted(path for path, *_ in container.chowned) == sorted(
        [str(deep.parent), str(deep)]
    )


def test_repaired_install_stays_shallow_on_later_starts(container, monkeypatch):
    """After one full repair a normal start lists a few top-level folders
    and changes nothing."""
    _runtime_user(monkeypatch, os.getuid())
    bootstrap.repair_runtime_ownership()
    assert container.chowned == []
    listed = []
    real_scandir = os.scandir

    def recording_scandir(path):
        listed.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", recording_scandir)

    bootstrap.repair_runtime_ownership()

    assert container.chowned == []
    assert str(container.data / "metadata/games") in listed
    assert str(container.data / "metadata/games/nes") not in listed
    assert str(container.data / "roms") not in listed
    assert str(container.data) not in listed


def test_repair_walks_again_when_shallow_check_finds_a_foreign_owner(
    container, monkeypatch
):
    """A root-owned file near the top (e.g. a downgrade ran) means a walk."""
    _runtime_user(monkeypatch, os.getuid())
    bootstrap.repair_runtime_ownership()
    deep = container.files["cover"]
    games = container.data / "metadata/games"
    _foreign_owned(monkeypatch, {str(games), str(deep)})

    bootstrap.repair_runtime_ownership()

    assert sorted(path for path, *_ in container.chowned) == sorted(
        [str(games), str(deep)]
    )


def test_repair_marker_of_another_version_means_a_full_walk(container, monkeypatch):
    _runtime_user(monkeypatch, os.getuid())
    bootstrap.repair_runtime_ownership()
    monkeypatch.setattr(
        bootstrap, "OWNERSHIP_REPAIR_VERSION", bootstrap.OWNERSHIP_REPAIR_VERSION + 1
    )
    deep = container.files["cover"]
    _foreign_owned(monkeypatch, {str(deep)})

    bootstrap.repair_runtime_ownership()

    assert [path for path, *_ in container.chowned] == [str(deep)]


def test_refused_repair_is_reported_and_startup_continues(
    container, monkeypatch, capsys
):
    """NFS root_squash refuses chown: one warning per root, no abort."""
    _runtime_user(monkeypatch, os.getuid() + 1)
    attempts = []

    def denied(path, uid, gid, *, follow_symlinks=True):
        attempts.append(str(path))
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "chown", denied)

    bootstrap.repair_runtime_ownership()

    roots = [str(container.data / "metadata"), str(container.log_file)]
    roots.append(str(Path(tempfile.tempdir or "") / "romhoard_uploads"))
    assert sorted(attempts) == sorted(roots)
    assert capsys.readouterr().err.count("Operation not permitted") == len(roots)


def test_repair_needs_root(container, monkeypatch):
    _runtime_user(monkeypatch, os.getuid() + 1)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    bootstrap.repair_runtime_ownership()

    assert container.chowned == []


def test_runtime_user_has_the_documented_uid_and_gid():
    """documentation/docker.md tells users to chown their ROMs to 1000:1000."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    useradd = next(
        line for line in dockerfile.splitlines() if "useradd" in line
    )
    assert "--uid 1000" in useradd
    assert "--user-group" in useradd
    assert useradd.rstrip().endswith(" romhoard")
