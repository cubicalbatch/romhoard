"""Download service module for ROM files and ROMSet bundles."""

import os
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Generator

from .archive import (
    ArchiveInfo,
    extract_file_from_archive,
    is_archive_file,
    list_archive_contents,
)
from .extensions import get_full_extension, is_non_rom_extension, load_non_rom_filenames
from .models import ROM, ROMSet
from .parser import get_stem_and_extension, parse_rom_filename
from .scanner import DISC_SHEET_EXTENSIONS, is_disc_set, to_absolute_path
from .slugs import sanitize_filename


def format_disc_filename(filename: str, disc: int | None) -> str:
    """Append `` (Disc N)`` only when ``disc`` is set and not already in ``filename``.

    Preserves compound extensions such as ``.p8.png`` and original extension casing.
    """
    if disc is None:
        return filename
    if parse_rom_filename(filename).get("disc") is not None:
        return filename
    stem, lowered_ext = get_stem_and_extension(filename)
    ext = filename[len(stem) :] if lowered_ext else ""
    return f"{stem} (Disc {disc}){ext}"


def deduplicate_zip_path(path: str, used_paths: set[str]) -> str:
    """Return ``path`` or a collision-free suffixed variant, recording it in ``used_paths``.

    Collision checks are case-insensitive so extracted ZIPs stay safe on
    case-insensitive filesystems, and compound extensions (e.g. ``.p8.png``)
    remain intact.
    """
    if path.lower() not in used_paths:
        used_paths.add(path.lower())
        return path

    parent, sep, name = path.rpartition("/")
    stem, lowered_ext = get_stem_and_extension(name)
    ext = name[len(stem) :] if lowered_ext else ""
    counter = 1
    while True:
        candidate = f"{parent}{sep}{stem}_{counter}{ext}"
        if candidate.lower() not in used_paths:
            used_paths.add(candidate.lower())
            return candidate
        counter += 1


def is_single_rom_archive(rom: ROM) -> bool:
    """Return True if the ROM lives in an archive that contains only this ROM.

    Logic: an archive is 1:1 when the database contains exactly one ROM with
    the same archive_path.

    Args:
        rom: ROM instance to check

    Returns:
        True if the ROM is in a 1:1 archive, False otherwise
    """
    if not rom.is_archived:
        return False
    return ROM.objects.filter(archive_path=rom.archive_path).count() == 1


def stands_for_archive(rom: ROM) -> bool:
    """Return True if an archived ROM stands for its whole archive.

    A scan (or upload) keeps one ROM for an archive holding one game, maybe
    in several files (a disc's sheet and tracks, a playlist and its discs),
    and names it after the archive. Each ROM of an expanded archive keeps its
    member's name, also when it is the last ROM left in its archive.

    Args:
        rom: ROM instance to check

    Returns:
        True if the ROM is its archive's only ROM and named after it.
    """
    return (
        rom.is_archived
        and rom.file_name == Path(rom.archive_path).name
        and is_single_rom_archive(rom)
    )


@dataclass(frozen=True)
class RomPart:
    """One file a ROM is delivered as (downloaded in a bundle, or sent).

    Attributes:
        name: The file's own name
        size: Size in bytes
        member: Member of the ROM's archive to extract, or None for the ROM's
            own file
    """

    name: str
    size: int
    member: str | None = None


@dataclass(frozen=True)
class DeliveredFile:
    """One file of a delivery and the path it is delivered under.

    Attributes:
        rom: ROM the file belongs to
        part: The file (`rom_parts`)
        path: Relative path to deliver it under: sanitized components joined
            by "/"
    """

    rom: ROM
    part: RomPart
    path: str


def _is_game_file(name: str) -> bool:
    """Whether an archive member may be game data, not a readme or artwork."""
    filename = Path(name).name
    return not (
        is_archive_file(filename)
        or filename.lower() in load_non_rom_filenames()
        or is_non_rom_extension(get_full_extension(filename))
    )


def _entry_rank(name: str, own_member: str) -> int:
    """Rank a game's file as the one frontends list: playlist, sheet, ROM."""
    extension = get_full_extension(Path(name).name)
    if extension == ".m3u":
        return 0
    if extension in DISC_SHEET_EXTENSIONS:
        return 1
    return 2 if name == own_member else 3


def _list_stood_archive(rom: ROM) -> list[ArchiveInfo] | None:
    """List the archive a ROM stands for (`stands_for_archive`).

    Returns:
        The archive's members; None for any other ROM, or when the archive
        cannot be read (extracting the ROM's own member then reports why).
    """
    if not stands_for_archive(rom):
        return None
    try:
        return list_archive_contents(to_absolute_path(rom.archive_path))
    except (OSError, ValueError):
        return None


def _parts_of(rom: ROM, members: list[ArchiveInfo] | None) -> list[RomPart]:
    """The files a ROM is delivered as, given its archive's members."""
    own_name = Path(rom.path_in_archive).name if rom.is_archived else rom.file_name
    own = [RomPart(own_name, rom.file_size)]
    if members is None or not is_disc_set(
        member.name for member in members if _is_game_file(member.name)
    ):
        return own
    members = sorted(
        members, key=lambda member: _entry_rank(member.name, rom.path_in_archive)
    )
    return [
        RomPart(Path(member.name).name, member.size, member.name) for member in members
    ]


def rom_parts(rom: ROM) -> list[RomPart]:
    """List the files a ROM is delivered as, without extracting anything.

    A loose ROM is its file; for an archive-as-ROM system (arcade, DOS) that
    file is the archive the emulator needs. A ROM of an expanded archive is
    its own member. A ROM standing for its whole archive is every member of
    the archive when its game files form one multi-file disc game
    (`is_disc_set`: a disc's sheet and tracks, audio tracks included; a
    playlist and its discs), so the game stays playable, with the entry file
    first (playlist, else disc sheet, else the ROM's member) for images to
    pair with. Otherwise it is its own member alone: the one game file,
    without the archive's readme or artwork, or a GoodMerge pack's preferred
    dump without the other copies. An unreadable archive gives the ROM's own
    member, whose extraction then reports the error.

    Args:
        rom: ROM to deliver

    Returns:
        The parts, entry file first.
    """
    return _parts_of(rom, _list_stood_archive(rom))


def _source_folder(rom: ROM, part: RomPart) -> tuple[str, ...]:
    """The folder a delivered file comes from; an archive counts as one."""
    if not rom.is_archived:
        return Path(rom.file_path).parent.parts
    archive = Path(rom.archive_path)
    member = PurePosixPath(part.member or rom.path_in_archive)
    return (*archive.parent.parts, archive.stem, *member.parent.parts)


def plan_delivery(roms: list[ROM]) -> list[DeliveredFile]:
    """Decide the paths the files of ROMs delivered together are given.

    Bundles, sends and extract downloads all deliver through this plan.
    Every file of every ROM (`rom_parts`) keeps its own name. A ROM delivered
    as one file gets its disc number, unless a disc sheet or playlist among
    the files may name it. When two files would share a name (per-disc
    folders inside an archive, discs in separate folders), every file keeps
    its folder below the one all of them share, so each sheet still finds
    its own tracks and playlists their discs. Each component is sanitized.

    Args:
        roms: ROMs delivered into one folder (a ROM set, or one ROM)

    Returns:
        The files, ROM by ROM, each ROM's entry file first.
    """
    roms_parts = [(rom, rom_parts(rom)) for rom in roms]
    preserve_names = any(
        get_full_extension(part.name) in DISC_SHEET_EXTENSIONS
        for _, parts in roms_parts
        for part in parts
    )
    files = [
        (
            rom,
            part,
            sanitize_filename(
                part.name
                if preserve_names or len(parts) > 1
                else format_disc_filename(part.name, rom.disc)
            ),
        )
        for rom, parts in roms_parts
        for part in parts
    ]
    names = {name.lower() for _, _, name in files}
    if len(names) == len(files):
        return [DeliveredFile(rom, part, name) for rom, part, name in files]

    folders = [_source_folder(rom, part) for rom, part, _ in files]
    shared = len(os.path.commonprefix(folders))
    return [
        DeliveredFile(
            rom,
            part,
            "/".join([*map(sanitize_filename, folder[shared:]), name]),
        )
        for (rom, part, name), folder in zip(files, folders)
    ]


@contextmanager
def get_rom_file(
    rom: ROM, member: str | None = None, temp_dir: str | Path | None = None
) -> Generator[tuple[str, str], None, None]:
    """
    Context manager yielding (file_path, filename) for a ROM.
    Extracts archived ROMs to temp, cleans up on exit.

    Args:
        rom: ROM instance to get file for
        member: Another member of the ROM's archive to yield instead of the
            ROM's own file (a `RomPart` of a ROM standing for its archive)
        temp_dir: Folder to extract into (a job's folder, which the bundle
            sweep removes after a killed worker); the system temp folder when
            None

    Yields:
        Tuple of (file_path, filename) where file_path is the path to the
        actual ROM file (temp file for archived ROMs) and filename is the
        original ROM filename.

    Raises:
        FileNotFoundError: If ROM file cannot be found or extracted
        IOError: If file extraction fails
        ValueError: If the archive member path is unsafe
    """
    if member is None and not rom.is_archived:
        # For loose ROMs, yield the original file path (resolved to absolute)
        yield (to_absolute_path(rom.file_path), rom.file_name)
        return

    # Resolve archive path to absolute
    archive_path = to_absolute_path(rom.archive_path)
    internal_path = member or rom.path_in_archive

    # Extract from archive to temp file
    temp_path = None
    try:
        # Use the member's own name (file_name may be the archive name)
        actual_filename = Path(internal_path).name
        extension = Path(actual_filename).suffix
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=extension, dir=temp_dir
        ) as temp_file:
            temp_path = temp_file.name

        # Extract the file from archive to temp location
        extract_file_from_archive(
            archive_path=archive_path,
            internal_path=internal_path,
            dest_path=temp_path,
        )

        yield (temp_path, actual_filename)
    finally:
        # Clean up temp file
        if temp_path and Path(temp_path).exists():
            Path(temp_path).unlink()


@contextmanager
def get_rom_file_as_stored(rom: ROM) -> Generator[tuple[str, str], None, None]:
    """Yield (path, filename) for the as-stored download mode.

    Cases:
    1. Loose ROM - return the file path directly.
    2. ROM standing for its archive, which holds no other game file than
       the ones it is delivered as (`rom_parts`) - serve the archive itself.
    3. Any other archived ROM (an expanded archive, or a GoodMerge pack of
       one release whose other dumps stay behind) - extract its own member.

    Args:
        rom: ROM instance to get file for

    Yields:
        Tuple of (file_path, filename) where file_path is the path to the
        file and filename is the name to use for the download.

    Raises:
        FileNotFoundError: If ROM file cannot be found or extracted
        IOError: If file extraction fails
    """
    if not rom.is_archived:
        # Loose file - just return the path (resolved to absolute)
        yield (to_absolute_path(rom.file_path), rom.file_name)
        return

    members = _list_stood_archive(rom)
    if members is not None:
        delivered = {
            part.member or rom.path_in_archive for part in _parts_of(rom, members)
        }
        if all(
            member.name in delivered for member in members if _is_game_file(member.name)
        ):
            archive_path = to_absolute_path(rom.archive_path)
            yield (archive_path, Path(archive_path).name)
            return

    with get_rom_file(rom) as result:
        yield result


def _create_bundle(roms: list[ROM], bundle_filename: str) -> tuple[str, str]:
    """ZIP the files of ROMs delivered together (`plan_delivery`).

    Files that cannot be read are skipped and listed in "missing_files.txt".

    Args:
        roms: ROMs to bundle
        bundle_filename: Suggested download name

    Returns:
        (temp_zip_path, bundle_filename); the caller removes the ZIP.

    Raises:
        FileNotFoundError: If there are no ROMs or every file is missing
    """
    if not roms:
        raise FileNotFoundError("No available ROMs")

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as temp_file:
        zip_path = temp_file.name

    try:
        missing_files = []
        added_files = 0
        used_paths: set[str] = set()

        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zipf:
            for file in plan_delivery(roms):
                try:
                    with get_rom_file(file.rom, file.part.member) as (rom_path, _):
                        zipf.write(
                            rom_path, deduplicate_zip_path(file.path, used_paths)
                        )
                        added_files += 1
                except (OSError, ValueError) as e:
                    # Missing file or unreadable/unsafe archive member:
                    # log it and continue
                    missing_files.append(f"{file.part.name}: {e}")

            if missing_files:
                zipf.writestr(
                    deduplicate_zip_path("missing_files.txt", used_paths),
                    "The following files could not be included:\n\n"
                    + "\n".join(missing_files),
                )

        if added_files == 0:
            raise FileNotFoundError(
                f"All files are missing: {', '.join(missing_files)}"
            )
        return (zip_path, bundle_filename)
    except Exception:
        Path(zip_path).unlink(missing_ok=True)
        raise


def create_romset_bundle(rom_set: ROMSet) -> tuple[str, str]:
    """Create a ZIP bundle of all ROMs in a ROMSet.

    Args:
        rom_set: ROMSet instance to create bundle for

    Returns:
        Tuple of (temp_zip_path, suggested_filename); the caller removes the
        ZIP.

    Raises:
        FileNotFoundError: If the ROMSet has no ROMs or every file is missing
        IOError: If ZIP creation fails
    """
    return _create_bundle(list(rom_set.roms.all()), get_romset_bundle_filename(rom_set))


def create_rom_bundle(rom: ROM) -> tuple[str, str]:
    """Create a ZIP bundle of the files one ROM is delivered as.

    The extract download of a ROM standing for a multi-file game (a disc's
    sheet and tracks) is this ZIP, named after the ROM.

    Args:
        rom: ROM to bundle

    Returns:
        Tuple of (temp_zip_path, suggested_filename); the caller removes the
        ZIP.

    Raises:
        FileNotFoundError: If every file is missing
    """
    return _create_bundle([rom], f"{Path(rom.file_name).stem}.zip")


def get_romset_bundle_filename(rom_set: ROMSet) -> str:
    """
    Generate filename like 'Game Name.zip' for a ROMSet.

    Args:
        rom_set: ROMSet instance to generate filename for

    Returns:
        Filename string for the ROMSet bundle
    """
    return f"{rom_set.game.name}.zip"
