"""Disc bundle exports preserve references to companion ROM files."""

import zipfile
from pathlib import Path

import pytest

from library.download import create_romset_bundle
from library.models import ROM, Game, ROMSet, System
from library.multidownload import create_multi_game_bundle


@pytest.mark.django_db
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("multi_game", [False, True])
@pytest.mark.parametrize("descriptor_extension", ["cue", "gdi", "m3u"])
def test_disc_bundle_preserves_companion_filenames(
    tmp_path, archived, multi_game, descriptor_extension
):
    system = System.objects.create(
        slug="disc-export",
        name="Disc export",
        extensions=[".bin", ".cue"],
        folder_names=[],
    )
    game = Game.objects.create(system=system, name="Adventure")
    rom_set = ROMSet.objects.create(game=game, source_path=str(tmp_path))
    game.default_rom_set = rom_set
    game.save()
    track_name = "Adventure (Disc 1).bin"
    descriptor_name = f"Adventure (Disc 1).{descriptor_extension}"
    contents = {
        track_name: b"disc contents",
        descriptor_name: {
            "cue": f'FILE "{track_name}" BINARY\n',
            "gdi": f'1\n1 0 4 2352 "{track_name}" 0\n',
            "m3u": f"{track_name}\n",
        }[descriptor_extension].encode(),
    }
    archive_path = tmp_path / "game.zip"
    if archived:
        with zipfile.ZipFile(archive_path, "w") as archive:
            for name, content in contents.items():
                archive.writestr(f"disc/{name}", content)
    for name, content in contents.items():
        if not archived:
            (tmp_path / name).write_bytes(content)
        ROM.objects.create(
            rom_set=rom_set,
            file_path=str(tmp_path / name),
            file_name=archive_path.name if archived else name,
            file_size=len(content),
            archive_path=str(archive_path) if archived else "",
            path_in_archive=f"disc/{name}" if archived else "",
            disc=1,
        )

    if multi_game:
        bundle_path = tmp_path / "bundle.zip"
        create_multi_game_bundle([game], bundle_path)
        prefix = "Adventure/"
    else:
        bundle_path, _ = create_romset_bundle(rom_set)
        prefix = ""
    try:
        with zipfile.ZipFile(bundle_path) as bundle:
            assert set(bundle.namelist()) == {prefix + name for name in contents}
            descriptor = bundle.read(prefix + descriptor_name).decode()
            assert track_name in descriptor
            assert bundle.read(prefix + track_name) == b"disc contents"
    finally:
        Path(bundle_path).unlink()


# Games stored as one ROM standing for its whole archive, as a scan stores
# them: (archive below the library root, its members, files a bundle or send
# delivers with the entry file first)
DISC_TRACK = b"\x00disc image"
WHOLE_ARCHIVE_GAMES = {
    "disc": (
        "ps1/Wild Arms (USA).zip",
        {
            "Wild Arms (USA) (Track 1).bin": DISC_TRACK,
            "Wild Arms (USA) (Track 2).wav": b"RIFF audio track",
            "Wild Arms (USA).cue": b'FILE "Wild Arms (USA) (Track 1).bin" BINARY\n'
            b'FILE "Wild Arms (USA) (Track 2).wav" WAVE\n',
        },
        [
            "Wild Arms (USA).cue",
            "Wild Arms (USA) (Track 1).bin",
            "Wild Arms (USA) (Track 2).wav",
        ],
    ),
    "playlist": (
        "ps1/Saga (USA).zip",
        {
            "Saga (USA) (Disc 1).cue": b'FILE "Saga (USA) (Disc 1).bin" BINARY\n',
            "Saga (USA) (Disc 1).bin": b"\x00disc one",
            "Saga (USA) (Disc 2).cue": b'FILE "Saga (USA) (Disc 2).bin" BINARY\n',
            "Saga (USA) (Disc 2).bin": b"\x00disc two",
            "Saga (USA).m3u": b"Saga (USA) (Disc 1).cue\nSaga (USA) (Disc 2).cue\n",
        },
        [
            "Saga (USA).m3u",
            "Saga (USA) (Disc 1).cue",
            "Saga (USA) (Disc 2).cue",
            "Saga (USA) (Disc 1).bin",
            "Saga (USA) (Disc 2).bin",
        ],
    ),
    # The emulator needs the arcade set's archive itself
    "arcade": (
        "arcade/pacman.zip",
        {"pacman.6e": b"chip e", "pacman.6f": b"chip f"},
        ["pacman.zip"],
    ),
    # One game file: its readme stays behind
    "single": (
        "gba/Alpha (USA).zip",
        {"readme.txt": b"read me", "Alpha (USA).gba": b"\x00alpha"},
        ["Alpha (USA).gba"],
    ),
}


def scan_whole_archive_game(tmp_path: Path, case: str) -> tuple[Game, dict]:
    """Scan one WHOLE_ARCHIVE_GAMES archive; return its game and the bytes
    each delivered file must have."""
    from unittest.mock import patch

    from library.scanner import scan_directory
    from library.system_loader import sync_systems

    sync_systems()
    relative, members, delivered = WHOLE_ARCHIVE_GAMES[case]
    archive = tmp_path / "roms" / relative
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    with patch("library.tasks.queue_game_followup", return_value=(False, False)):
        result = scan_directory(str(tmp_path / "roms"), fetch_metadata=False)
    assert result["errors"] == []
    rom = ROM.objects.select_related("rom_set__game").get()
    assert rom.file_name == archive.name  # one ROM stands for the archive
    contents = {**members, archive.name: archive.read_bytes()}
    return rom.rom_set.game, {name: contents[name] for name in delivered}


@pytest.mark.django_db
@pytest.mark.parametrize("case", list(WHOLE_ARCHIVE_GAMES))
def test_bundles_deliver_the_whole_game_a_rom_stands_for(tmp_path, case):
    """A disc archive's sheet travels with its tracks (audio included) and a
    playlist with its discs, all under their own names; an arcade set stays
    an archive."""
    from library.multidownload import iter_romset_files

    game, expected = scan_whole_archive_game(tmp_path, case)
    rom_set = game.default_rom_set
    assert rom_set is not None

    # The entry file comes first: the bundle's image is named after it
    assert [name for name, _ in iter_romset_files(rom_set)] == list(expected)

    bundle_path = tmp_path / "bundle.zip"
    create_multi_game_bundle([game], bundle_path)
    romset_bundle, _ = create_romset_bundle(rom_set)
    try:
        for path, prefix in ((bundle_path, f"{game.name}/"), (romset_bundle, "")):
            with zipfile.ZipFile(path) as bundle:
                assert sorted(bundle.namelist()) == sorted(
                    prefix + name for name in expected
                )
                for name, data in expected.items():
                    assert bundle.read(prefix + name) == data
    finally:
        Path(romset_bundle).unlink()


@pytest.mark.django_db
def test_rom_of_an_expanded_archive_is_delivered_alone(tmp_path):
    """Each ROM of a GoodMerge pack is only its own dump, also when it is
    the only ROM left in its archive."""
    from library.multidownload import iter_romset_files
    from library.scanner import scan_directory
    from library.system_loader import sync_systems

    sync_systems()
    archive = tmp_path / "roms" / "nes" / "Contra.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Contra (J).nes", b"\x00japan")
        zf.writestr("Contra (U) [!].nes", b"\x00usa")
    scan_directory(str(tmp_path / "roms"), fetch_metadata=False)
    japan = ROM.objects.get(file_name="Contra (J).nes")
    ROM.objects.exclude(pk=japan.pk).delete()

    assert [name for name, _ in iter_romset_files(japan.rom_set)] == ["Contra (J).nes"]


def scan_archives(tmp_path: Path, archives: dict[str, dict[str, bytes]]) -> Game:
    """Scan archives (path below the library root: members); return the game."""
    from unittest.mock import patch

    from library.scanner import scan_directory
    from library.system_loader import sync_systems

    sync_systems()
    for relative, members in archives.items():
        archive = tmp_path / "roms" / relative
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
    with patch("library.tasks.queue_game_followup", return_value=(False, False)):
        result = scan_directory(str(tmp_path / "roms"), fetch_metadata=False)
    assert result["errors"] == []
    return Game.objects.get()


def bundled_files(tmp_path: Path, game: Game) -> list[dict[str, bytes]]:
    """Files of the game's default ROM set as both bundle kinds deliver them."""
    rom_set = game.default_rom_set
    assert rom_set is not None
    multi_game = tmp_path / "bundle.zip"
    create_multi_game_bundle([game], multi_game)
    romset_bundle, _ = create_romset_bundle(rom_set)
    try:
        bundles = []
        for path, prefix in ((multi_game, f"{game.name}/"), (romset_bundle, "")):
            with zipfile.ZipFile(path) as bundle:
                bundles.append(
                    {
                        name.removeprefix(prefix): bundle.read(name)
                        for name in bundle.namelist()
                    }
                )
        return bundles
    finally:
        Path(romset_bundle).unlink()


# One archive, one folder per disc; each sheet names its own disc's track
PER_DISC_FOLDERS = {
    "Disc 1/Epic.cue": b'FILE "Epic.bin" BINARY\n',
    "Disc 1/Epic.bin": b"\x00disc one",
    "Disc 2/Epic.cue": b'FILE "Epic.bin" BINARY\n',
    "Disc 2/Epic.bin": b"\x00disc two",
}


@pytest.mark.django_db
def test_discs_sharing_file_names_keep_their_archive_folders(tmp_path):
    """Renaming a disc's sheet ("Epic_1.cue") would load disc 1's track."""
    game = scan_archives(tmp_path, {"ps1/Epic (USA).zip": PER_DISC_FOLDERS})

    for files in bundled_files(tmp_path, game):
        assert files == PER_DISC_FOLDERS


@pytest.mark.django_db
def test_discs_in_archives_with_the_same_members_keep_apart(tmp_path):
    """Each disc archive's files go to a folder named after the archive."""
    system = System.objects.create(
        slug="same-members",
        name="Same members",
        extensions=[".cue", ".bin"],
        folder_names=[],
    )
    game = Game.objects.create(system=system, name="Epic")
    rom_set = ROMSet.objects.create(game=game, region="USA")
    game.default_rom_set = rom_set
    game.save()
    expected = {}
    for disc in (1, 2):
        archive = tmp_path / f"Epic (USA) (Disc {disc}).zip"
        members = {
            "Epic.cue": b'FILE "Epic.bin" BINARY\n',
            "Epic.bin": f"\x00disc {disc}".encode(),
        }
        with zipfile.ZipFile(archive, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
                expected[f"{archive.stem}/{name}"] = data
        ROM.objects.create(
            rom_set=rom_set,
            file_path=str(archive),
            file_name=archive.name,
            file_size=archive.stat().st_size,
            archive_path=str(archive),
            path_in_archive="Epic.cue",
            disc=disc,
        )

    for files in bundled_files(tmp_path, game):
        assert files == expected


@pytest.mark.django_db
def test_disc_numbers_are_added_only_without_sheets(tmp_path):
    """Loose discs named alike get their disc numbers, flat; no folders."""
    system = System.objects.create(
        slug="disc-numbers", name="Disc numbers", extensions=[".iso"], folder_names=[]
    )
    game = Game.objects.create(system=system, name="Saga")
    rom_set = ROMSet.objects.create(game=game)
    game.default_rom_set = rom_set
    game.save()
    for disc in (1, 2):
        path = tmp_path / f"cd{disc}" / "Saga.iso"
        path.parent.mkdir()
        path.write_bytes(f"disc {disc}".encode())
        ROM.objects.create(
            rom_set=rom_set,
            file_path=str(path),
            file_name=path.name,
            file_size=6,
            disc=disc,
        )

    for files in bundled_files(tmp_path, game):
        assert files == {"Saga (Disc 1).iso": b"disc 1", "Saga (Disc 2).iso": b"disc 2"}


# A GoodMerge pack of one release: dumps of one game, no sheet or playlist
GOODMERGE_DUMPS = {
    "Contra (U) [b1].nes": b"\x00bad dump",
    "Contra (U) [!].nes": b"\x00verified",
    "Contra (U) [h1].nes": b"\x00hack",
    "Contra (U) [t1].nes": b"\x00trainer",
}


@pytest.mark.django_db
def test_single_release_goodmerge_pack_delivers_only_its_stored_dump(tmp_path, client):
    """Bundles and both download modes give the verified dump alone; an
    emulator opening the archive could load the bad dump first."""
    from django.urls import reverse

    game = scan_archives(tmp_path, {"nes/Contra.zip": GOODMERGE_DUMPS})
    rom = ROM.objects.get(rom_set__game=game)
    assert rom.path_in_archive == "Contra (U) [!].nes"

    for files in bundled_files(tmp_path, game):
        assert files == {"Contra (U) [!].nes": b"\x00verified"}
    for suffix in ("", "?mode=extract"):
        response = client.get(reverse("library:download_rom", args=[rom.pk]) + suffix)
        assert response.status_code == 200
        assert 'filename="Contra (U) [!].nes"' in response["Content-Disposition"]
        assert b"".join(response.streaming_content) == b"\x00verified"
