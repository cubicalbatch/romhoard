"""Prepare persistent state before Docker starts application processes."""

from collections.abc import Iterator
import errno
import json
import os
from pathlib import Path
import pwd
import stat
import sys
import tempfile

RUNTIME_USER = "romhoard"
PROJECT_DIR = Path(__file__).resolve().parent.parent
# Directories the app creates below tempfile.gettempdir().
APP_TEMP_DIRS = ("romhoard_uploads", "romhoard_downloads", "romhoard_cover_uploads")
# File in the data directory naming the roots a full ownership repair
# finished for, and the repair version it was made for.
OWNERSHIP_MARKER = ".ownership_repaired"
# Bump when a release may have left foreign-owned files again: every root
# then gets one more full walk.
OWNERSHIP_REPAIR_VERSION = 1


def _data_dir() -> Path:
    """Return the persistent data directory (DATA_DIR, default <project>/data)."""
    return Path(os.environ.get("DATA_DIR", PROJECT_DIR / "data"))


def _warn(message: str) -> None:
    print(f"bootstrap: {message}", file=sys.stderr)


def prepare_runtime_secret() -> None:
    """Keep one private key readable by the supervised application user.

    Docker's entrypoint runs bootstrap as root, then drops privileges to
    romhoard for migrations, web, and worker processes. Only the data
    directory and key need ownership preparation here; see
    repair_runtime_ownership() for files older images wrote.

    With DJANGO_SECRET_KEY set no key file is needed, so a data volume that
    refuses ownership changes (read-only, NFS root_squash) is reported and
    startup continues. Without it, an installation whose data volume is
    mounted read-only keeps the key it already has: ownership preparation is
    impossible there, but the key was provisioned together with that mount.
    A key created on this startup must still be handed to the runtime user,
    so its preparation failure aborts.
    """
    data_dir = _data_dir()
    secret_file = data_dir / ".secret_key"
    key_existed = secret_file.is_file()
    env_key = bool(os.environ.get("DJANGO_SECRET_KEY"))

    # Importing romhoard.settings evaluates SECRET_KEY = _get_secret_key(); only
    # call _get_secret_key() explicitly if settings was already imported.
    already_loaded = "romhoard.settings" in sys.modules
    from .settings import _get_secret_key

    if already_loaded:
        _get_secret_key()

    if os.geteuid() != 0:
        return

    user = pwd.getpwnam(RUNTIME_USER)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        os.chown(data_dir, user.pw_uid, user.pw_gid)
        if not env_key:
            os.chown(secret_file, user.pw_uid, user.pw_gid)
            secret_file.chmod(0o600)
    except OSError as exc:
        if env_key:
            _warn(f"cannot give {data_dir} to {RUNTIME_USER}: {exc}")
            return
        if key_existed and exc.errno == errno.EROFS:
            return
        raise


def _inside(path: str, parent: str | None) -> bool:
    """Return whether path is parent or lies below it."""
    return parent is not None and os.path.commonpath([path, parent]) == parent


def _walk(
    root: str, excluded: str | None, max_depth: int | None = None
) -> Iterator[tuple[str, os.stat_result]]:
    """Yield root and the entries below it with their lstat results.

    Never follows symlinks and skips other mounts and the excluded tree.
    With max_depth, only directories fewer than max_depth levels below root
    are listed.
    """
    root_stat = os.lstat(root)
    yield root, root_stat
    pending = [(root, 0)] if stat.S_ISDIR(root_stat.st_mode) else []
    while pending:
        directory, depth = pending.pop()
        if max_depth is not None and depth >= max_depth:
            continue
        with os.scandir(directory) as entries:
            for entry in entries:
                if _inside(entry.path, excluded):
                    continue
                entry_stat = entry.stat(follow_symlinks=False)
                if entry_stat.st_dev != root_stat.st_dev:
                    continue
                yield entry.path, entry_stat
                if stat.S_ISDIR(entry_stat.st_mode):
                    pending.append((entry.path, depth + 1))


def _app_write_roots(excluded: str | None) -> list[str]:
    """Return the existing, distinct roots of what the app writes.

    Only RomHoard's own directories, located as the app does without the
    database: the metadata image storage (IMAGE_STORAGE_PATH, else
    ROM_LIBRARY_ROOT/images, else <project>/data/images) and the collection
    exports next to it, LOG_FILE and the app's temp directories. The rest of
    the data volume is never walked, since a scan path may live there, and
    paths inside the ROM library are left out.
    """
    image_path = os.environ.get("IMAGE_STORAGE_PATH")
    rom_root = os.environ.get("ROM_LIBRARY_ROOT")
    if image_path:
        storage = [Path(image_path), Path(image_path) / "exports"]
    elif rom_root:
        storage = [Path(rom_root) / "images", Path(rom_root) / "exports"]
    else:
        storage = [PROJECT_DIR / "data/images", PROJECT_DIR / "data/exports"]
    candidates = list(storage)
    if log_file := os.environ.get("LOG_FILE"):
        candidates.append(Path(log_file))
    temp_root = Path(tempfile.gettempdir())
    candidates += [temp_root / name for name in APP_TEMP_DIRS]

    roots: list[str] = []
    for candidate in candidates:
        path = os.path.realpath(candidate)
        if (
            os.path.lexists(path)
            and not _inside(path, excluded)
            and not any(_inside(path, root) for root in roots)
        ):
            roots.append(path)
    return roots


def _read_repaired_roots(marker: Path) -> set[str]:
    """Return the roots the marker lists for the current repair version."""
    try:
        recorded = json.loads(marker.read_text())
    except (OSError, ValueError):
        return set()
    if not isinstance(recorded, dict):
        return set()
    if recorded.get("version") != OWNERSHIP_REPAIR_VERSION:
        return set()
    return set(recorded.get("roots", []))


def _write_repaired_roots(marker: Path, roots: set[str]) -> None:
    """Record the fully repaired roots; a read-only volume just walks again."""
    content = {"version": OWNERSHIP_REPAIR_VERSION, "roots": sorted(roots)}
    try:
        marker.write_text(json.dumps(content))
    except OSError:
        pass


def repair_runtime_ownership() -> None:
    """Give files that older, root-run images wrote back to the runtime user.

    Web and worker containers used to run as root, so the metadata, images,
    exports, collection covers, logs and temp directories they wrote may be
    root-owned, and unwritable now that every app process runs as romhoard.
    Each root (_app_write_roots) gets one full walk, after which the marker
    file records it for OWNERSHIP_REPAIR_VERSION; later starts only check it
    and the entries up to two levels below it, walking again when one of
    those has another owner. The ROM library, other mounts and symlink
    targets are never touched. Repair is best effort: a failure is reported
    and startup goes on.

    Bootstrap runs before the database is up, so a metadata path set in the
    app's settings (the metadata_image_path setting) instead of
    IMAGE_STORAGE_PATH is not repaired; neither are scan paths.
    """
    if os.geteuid() != 0:
        return
    user = pwd.getpwnam(RUNTIME_USER)
    rom_root = os.environ.get("ROM_LIBRARY_ROOT")
    excluded = os.path.realpath(rom_root) if rom_root else None

    if log_file := os.environ.get("LOG_FILE"):
        # The log handler opens LOG_FILE as romhoard, maybe in a root-owned
        # directory that older images wrote to as root.
        try:
            Path(log_file).touch(exist_ok=True)
        except OSError:
            pass

    marker = _data_dir() / OWNERSHIP_MARKER
    recorded = _read_repaired_roots(marker)
    repaired: set[str] = set()
    for root in _app_write_roots(excluded):
        try:
            if root in recorded and all(
                entry.st_uid == user.pw_uid
                for _, entry in _walk(root, excluded, max_depth=2)
            ):
                repaired.add(root)
                continue
            announced = False
            for path, entry in _walk(root, excluded):
                if entry.st_uid == user.pw_uid:
                    continue
                if not announced:
                    print(f"bootstrap: giving files in {root} to {RUNTIME_USER}")
                    announced = True
                os.chown(path, user.pw_uid, user.pw_gid, follow_symlinks=False)
            repaired.add(root)
        except OSError as exc:
            _warn(f"cannot give {root} to {RUNTIME_USER}: {exc}")
    if repaired != recorded:
        _write_repaired_roots(marker, repaired)


def main() -> None:
    """Prepare the secret key, then ownership of the app's files."""
    prepare_runtime_secret()
    repair_runtime_ownership()


if __name__ == "__main__":
    main()
