"""Tests for the ROM scanner."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from library.scanner import (
    detect_image_type,
    is_bios_file,
    match_by_folder,
    normalize_name_for_matching,
    should_expand_archive,
    to_absolute_path,
)
from library.archive import ArchiveInfo


# -----------------------------------------------------------------------------
# Tests for is_bios_file
# -----------------------------------------------------------------------------


class TestIsBiosFile:
    """Tests for is_bios_file function."""

    @pytest.mark.parametrize(
        "filename,path,expected",
        [
            # Filename starts with "bios" not followed by a letter (various
            # cases), as emulator BIOS names do
            ("bios.bin", "/roms/snes/bios.bin", True),
            ("BIOS.bin", "/roms/snes/BIOS.bin", True),
            ("BIOS.BIN", "/roms/snes/BIOS.BIN", True),
            ("Bios.bin", "/roms/snes/Bios.bin", True),
            ("bios_ps2.bin", "/roms/ps2/bios_ps2.bin", True),
            ("bios7.bin", "/roms/nds/bios7.bin", True),
            ("bios9.bin", "/roms/nds/bios9.bin", True),
            ("bios_CD_U.bin", "/roms/segacd/bios_CD_U.bin", True),
            ("bios.gg", "/roms/gg/bios.gg", True),
            ("bios.min", "/roms/pokemini/bios.min", True),
            ("bios-something.rom", "/roms/msx/bios-something.rom", True),
            ("bios (USA).bin", "/roms/psx/bios (USA).bin", True),
            # No-Intro names BIOS dumps with a leading "[BIOS]" tag
            (
                "[BIOS] Game Boy Advance (World).gba",
                "/roms/gba/[BIOS] Game Boy Advance (World).gba",
                True,
            ),
            (
                "[BIOS] SNK Neo Geo Pocket (Japan, Europe) (En,Ja).ngp",
                "/roms/ngp/[BIOS] SNK Neo Geo Pocket (Japan, Europe) (En,Ja).ngp",
                True,
            ),
            ("[bios] Something.zip", "/roms/psx/[bios] Something.zip", True),
            # BIOS anywhere in filename as a standalone word or tag
            ("0001 - [BIOS] GBA.gba", "/roms/gba/0001 - [BIOS] GBA.gba", True),
            ("gba_bios.bin", "/roms/gba/gba_bios.bin", True),
            ("dc_bios.bin", "/roms/dreamcast/dc_bios.bin", True),
            (
                "Sega CD (USA) [BIOS].bin",
                "/roms/segacd/Sega CD (USA) [BIOS].bin",
                True,
            ),
            # Path contains "bios" directory (various cases)
            ("system.dat", "/roms/snes/bios/system.dat", True),
            ("system.dat", "/roms/snes/BIOS/system.dat", True),
            ("system.dat", "/roms/snes/Bios/system.dat", True),
            ("scph1001.bin", "/home/user/roms/ps1/bios/scph1001.bin", True),
            # Normal game files (not BIOS)
            ("Super Mario World.sfc", "/roms/snes/Super Mario World.sfc", False),
            ("symbios.gba", "/roms/gba/symbios.gba", False),  # bios in middle
            ("Symbiosis.gba", "/roms/gba/Symbiosis.gba", False),
            ("Bionic Commando.nes", "/roms/nes/Bionic Commando.nes", False),
            ("game.rom", "/roms/mybiosfiles/game.rom", False),  # not exact match
            # Titles that merely start with the letters "bios"
            (
                "BioShock - The Collection [01004A400C320000].nsp",
                "/roms/Switch/BioShock - The Collection [01004A400C320000].nsp",
                False,
            ),
            ("BioShock (USA).iso", "/roms/PS3/BioShock (USA).iso", False),
            ("BIOSHOCK 2 (USA).iso", "/roms/XBOX360/BIOSHOCK 2 (USA).iso", False),
            ("BioShock 2.zip", "/roms/PS3/BioShock 2.zip", False),
            ("Bioshock Infinite.iso", "/roms/PS3/Bioshock Infinite.iso", False),
            ("Biosphere (Europe).iso", "/roms/PS2/Biosphere (Europe).iso", False),
            # Tags that merely mention a BIOS describe a game
            (
                "BS Fire Emblem - Akaneia Senki Hen - Dai-2-wa - Akai Ryuu Kishi"
                " (Japan) (SoundLink) [T-En by Darrman v1.01] [req BS-X bios].zip",
                "/roms/Satellaview/BS Fire Emblem [req BS-X bios].zip",
                False,
            ),
            ("Some Game (USA) (No BIOS).chd", "/roms/PS1/Some Game.chd", False),
            (
                "Pokemon Emerald (USA) [No BIOS Intro].gba",
                "/roms/gba/Pokemon Emerald (USA) [No BIOS Intro].gba",
                False,
            ),
            ("Metal Slug (Uni-BIOS).neo", "/roms/neogeo/Metal Slug.neo", False),
            # The word in the title, or an exact (BIOS) tag, is a BIOS
            ("GBA BIOS.zip", "/roms/gba/GBA BIOS.zip", True),
            (
                "Majesco Game Gear BIOS (U) [!].gg",
                "/roms/gg/Majesco Game Gear BIOS (U) [!].gg",
                True,
            ),
            ("PlayStation (USA) (BIOS).bin", "/roms/psx/PlayStation.bin", True),
            (
                "Z64 BIOS V2.17 by zmod.onestop.net (ORB HDisk ZIP250 Hack).bin",
                "/roms/n64/Z64 BIOS V2.17.bin",
                True,
            ),
            ("BS-X BIOS (J) [T Eng1.1].zip", "/roms/snes/BS-X BIOS (J).zip", True),
            # A game combined with its BIOS is a game: GoodSNES's Sufami
            # Turbo "Game + ST BIOS", whose "+" some tools turn into spaces
            (
                "Crayon Shin-chan - Nagagutsu Dobon!!   ST BIOS (ST) [h1].smc",
                "/roms/snes/Crayon Shin-chan - Nagagutsu Dobon!!   ST BIOS (ST) [h1].smc",
                False,
            ),
            (
                "Bishoujo Senshi Sailor Moon S - Fuwa Fuwa Panic 2   ST BIOS (ST) [h1].smc",
                "/roms/snes/Sailor Moon S.smc",
                False,
            ),
            ("Poi Poi Ninja + ST BIOS (ST).smc", "/roms/snes/Poi Poi Ninja.smc", False),
        ],
    )
    def test_bios_detection(self, filename, path, expected):
        """Test BIOS file detection with various inputs."""
        assert is_bios_file(filename, path) is expected

    def test_empty_inputs(self):
        """Empty inputs should not match as BIOS."""
        assert is_bios_file("", "") is False
        assert is_bios_file("game.bin", "") is False


# -----------------------------------------------------------------------------
# Tests for detect_image_type
# -----------------------------------------------------------------------------


class TestDetectImageType:
    """Tests for detect_image_type function."""

    @pytest.mark.parametrize(
        "path,expected",
        [
            # Explicit patterns
            ("/roms/gba/mix/AdvanceWars.png", "mix"),
            ("/roms/gba/box/AdvanceWars.png", "cover"),
            ("/roms/gba/cover/AdvanceWars.png", "cover"),
            ("/roms/gba/screenshot/AdvanceWars.png", "screenshot"),
            # Combined patterns -> mix
            ("/roms/gba/box_screenshot/AdvanceWars.png", "mix"),
            # Case insensitivity
            ("/roms/gba/BOX/AdvanceWars.png", "cover"),
            ("/roms/gba/Screenshot/AdvanceWars.png", "screenshot"),
            ("/roms/gba/MIX/AdvanceWars.png", "mix"),
            # Pattern in filename
            ("/roms/gba/AdvanceWars_box.png", "cover"),
            # No match -> empty string
            ("/roms/gba/AdvanceWars.png", ""),
            # Words only: an Xbox folder holds no box art, a remix no mix
            ("Xbox/Halo (USA).png", ""),
            ("NES/Remix (USA).png", ""),
            ("NES/boxart/Remix (USA).png", "cover"),
            ("NES/mixrbv2/Contra (USA).png", "mix"),
        ],
    )
    def test_image_type_detection(self, path, expected):
        """Test image type detection from path patterns."""
        assert detect_image_type(path) == expected

    def test_priority_mix_takes_precedence(self):
        """Test that 'mix' takes precedence over other patterns."""
        assert detect_image_type("/roms/gba/mix_box_screenshot/game.png") == "mix"

    def test_empty_path(self):
        """Empty path returns empty string."""
        assert detect_image_type("") == ""


# -----------------------------------------------------------------------------
# Tests for normalize_name_for_matching
# -----------------------------------------------------------------------------


class TestNormalizeNameForMatching:
    """Tests for normalize_name_for_matching function."""

    @pytest.mark.parametrize(
        "input_name,expected",
        [
            # Lowercase conversion
            ("Super Mario World", "super mario world"),
            ("ZELDA", "zelda"),
            # Underscore to space
            ("Super_Mario_World", "super mario world"),
            # Punctuation removal
            ("Zelda: A Link to the Past", "zelda a link to the past"),
            ("Pac-Man", "pacman"),
            ("Rock 'n' Roll Racing", "rock n roll racing"),
            # Whitespace normalization
            ("Super  Mario   World", "super mario world"),
            ("  Game Name  ", "game name"),
            # Combined
            (
                "The_Legend_of_Zelda:_Ocarina_of_Time",
                "the legend of zelda ocarina of time",
            ),
        ],
    )
    def test_name_normalization(self, input_name, expected):
        """Test name normalization for matching."""
        assert normalize_name_for_matching(input_name) == expected

    def test_empty_string(self):
        """Empty string normalizes to empty string."""
        assert normalize_name_for_matching("") == ""

    def test_whitespace_only(self):
        """Whitespace-only string normalizes to empty string."""
        assert normalize_name_for_matching("   ") == ""


# -----------------------------------------------------------------------------
# Tests for to_absolute_path
# -----------------------------------------------------------------------------


class TestPathConversion:
    """Tests for path conversion functions."""

    def test_to_absolute_path_with_library_root(self, settings):
        """Converts relative path to absolute when library root is set."""
        settings.ROM_LIBRARY_ROOT = "/roms"
        assert to_absolute_path("gba/game.gba") == "/roms/gba/game.gba"

    def test_to_absolute_path_without_library_root(self, settings):
        """Returns path unchanged when no library root."""
        settings.ROM_LIBRARY_ROOT = ""
        assert to_absolute_path("gba/game.gba") == "gba/game.gba"

    def test_to_absolute_path_already_absolute(self, settings):
        """Returns absolute paths unchanged."""
        settings.ROM_LIBRARY_ROOT = "/roms"
        assert to_absolute_path("/roms/gba/game.gba") == "/roms/gba/game.gba"


# -----------------------------------------------------------------------------
# Tests for match_by_folder
# -----------------------------------------------------------------------------


class TestMatchByFolder:
    """Tests for match_by_folder function."""

    def test_matches_folder_name(self):
        """Matches system by folder name in path."""
        mock_system = MagicMock()
        mock_system.folder_names = ["GBA", "GameBoyAdvance"]

        path = Path("/roms/GBA/game.gba")
        result = match_by_folder(path, [mock_system])

        assert result == mock_system

    def test_case_insensitive_match(self):
        """Folder matching is case insensitive."""
        mock_system = MagicMock()
        mock_system.folder_names = ["GBA"]

        path = Path("/roms/gba/game.gba")
        result = match_by_folder(path, [mock_system])

        assert result == mock_system

    def test_nested_folder_match(self):
        """Matches folder names in nested paths."""
        mock_system = MagicMock()
        mock_system.folder_names = ["GBA"]

        path = Path("/home/user/roms/GBA/USA/game.gba")
        result = match_by_folder(path, [mock_system])

        assert result == mock_system

    def test_no_match_returns_none(self):
        """Returns None when no folder matches."""
        mock_system = MagicMock()
        mock_system.folder_names = ["GBA"]

        path = Path("/roms/snes/game.sfc")
        result = match_by_folder(path, [mock_system])

        assert result is None


# -----------------------------------------------------------------------------
# Tests for should_expand_archive
# -----------------------------------------------------------------------------


class TestShouldExpandArchive:
    """Tests for should_expand_archive function."""

    def test_single_file_no_expand(self):
        """Single file archives should not be expanded."""
        rom_files = [ArchiveInfo("game.gba", 1000)]
        assert should_expand_archive(rom_files) is False

    def test_empty_archive_no_expand(self):
        """Empty archives should not be expanded."""
        assert should_expand_archive([]) is False

    def test_same_game_multiple_discs_no_expand(self):
        """Multi-disc games with same name should not be expanded."""
        rom_files = [
            ArchiveInfo("Final Fantasy VII (Disc 1).bin", 1000),
            ArchiveInfo("Final Fantasy VII (Disc 2).bin", 1000),
            ArchiveInfo("Final Fantasy VII (Disc 3).bin", 1000),
        ]
        assert should_expand_archive(rom_files) is False

    def test_different_games_should_expand(self):
        """Different games in archive should trigger expansion."""
        rom_files = [
            ArchiveInfo("Super Mario World.sfc", 1000),
            ArchiveInfo("Zelda - A Link to the Past.sfc", 1000),
        ]
        assert should_expand_archive(rom_files) is True

    def test_case_insensitive_game_name_comparison(self):
        """Game name comparison is case insensitive."""
        rom_files = [
            ArchiveInfo("GAME.gba", 1000),
            ArchiveInfo("game.gba", 1000),  # Same name, different case
        ]
        # Same game name (case insensitive) -> don't expand
        assert should_expand_archive(rom_files) is False

    def test_nested_paths_use_filename_only(self):
        """Uses only filename, not path, for game name comparison."""
        rom_files = [
            ArchiveInfo("USA/Super Mario.gba", 1000),
            ArchiveInfo("EUR/Super Mario.gba", 1000),
        ]
        # Same game name from different folders -> don't expand
        assert should_expand_archive(rom_files) is False

    def test_goodmerge_different_regions_should_expand(self):
        """GoodMerge archive with multiple regions of same game must expand."""
        rom_files = [
            ArchiveInfo("Super Mario World (USA).sfc", 1000),
            ArchiveInfo("Super Mario World (Europe).sfc", 1000),
        ]
        assert should_expand_archive(rom_files) is True

    def test_goodmerge_different_revisions_should_expand(self):
        """GoodMerge archive with multiple revisions of same game must expand."""
        rom_files = [
            ArchiveInfo("Super Mario World (USA).sfc", 1000),
            ArchiveInfo("Super Mario World (USA) (Rev 1).sfc", 1000),
        ]
        assert should_expand_archive(rom_files) is True

    @pytest.mark.parametrize(
        "names",
        [
            # A cue sheet and its track, which carries no region
            ["Wild Arms (USA).cue", "Wild Arms.bin"],
            ["Sonic CD (USA).cue", "Sonic CD (Track 01).bin", "Sonic CD (Track 02).bin"],
            # Discs of one game, even when one disc is a later revision
            ["Game (USA) (Disc 1).chd", "Game (USA) (Disc 2) (Rev 1).chd"],
            ["Game (USA) (Disc 1).chd", "Game (Europe) (Disc 2).chd"],
            # A playlist with its disks
            [
                "Turrican.m3u",
                "Turrican (Europe) (Disk 1 of 2).adf",
                "Turrican (Europe) (Disk 2 of 2).adf",
            ],
            ["Game (USA).gdi", "Game (USA) (Rev 1) (Track 1).bin"],
        ],
    )
    def test_one_disc_game_never_expands_on_variants(self, names):
        """Splitting a disc game would leave a download holding one file."""
        rom_files = [ArchiveInfo(name, 1000) for name in names]
        assert should_expand_archive(rom_files) is False

    def test_member_without_region_is_not_another_variant(self):
        """An untagged member says nothing about its region."""
        rom_files = [ArchiveInfo("Contra.nes", 1000), ArchiveInfo("Contra (U).nes", 1000)]
        assert should_expand_archive(rom_files) is False

    def test_cue_and_bin_same_variant_no_expand(self):
        """Single-game .cue + .bin archive should not expand."""
        rom_files = [
            ArchiveInfo("Castlevania (USA).cue", 200),
            ArchiveInfo("Castlevania (USA) (Track 1).bin", 10000),
            ArchiveInfo("Castlevania (USA) (Track 2).bin", 20000),
        ]
        assert should_expand_archive(rom_files) is False


class TestIsDiscSet:
    """Contract C-disc: archive members forming one multi-file disc game."""

    @pytest.mark.parametrize(
        "names",
        [
            ["Wild Arms (USA).cue", "Wild Arms.bin"],
            ["Game (USA).gdi", "Game (USA) (Track 1).bin", "Game (USA) (Track 2).raw"],
            ["Game.ccd", "Game.img", "Game.sub"],
            ["Game.mds", "Game.mdf"],
            ["Game.toc", "Game.bin"],
            ["Turrican.m3u", "Turrican (Disk 1).adf", "Turrican (Disk 2).adf"],
            ["FF7 (USA) (Disc 1).chd", "FF7 (USA) (Disc 2).chd"],
            ["Sonic CD (Track 01).bin", "Sonic CD (Track 02).bin"],
            ["Game - CD1.iso", "Game - CD2.iso"],
            # Floppies and tape sides only work together too
            ["Turrican (Europe) (Disk 1 of 2).adf", "Turrican (Europe) (Disk 2 of 2).adf"],
            ["Elite (Side A).tap", "Elite (Side B).tap"],
            # Members are judged by their base names
            ["Disc 1/Epic (USA).cue", "Disc 1/Epic (USA).bin"],
        ],
    )
    def test_disc_sets(self, names):
        from library.scanner import is_disc_set

        assert is_disc_set(names) is True
        assert is_disc_set(iter(names)) is True

    @pytest.mark.parametrize(
        "names",
        [
            [],
            ["Game (USA).cue"],
            ["Game (USA) (Disc 1).chd"],
            # GoodMerge dumps of one release are copies, not parts
            ["Contra (U) [b1].nes", "Contra (U) [!].nes", "Contra (U) [h1].nes"],
            ["Super Mario World (USA).sfc", "Super Mario World (Europe).sfc"],
            ["Game.nes", "readme.txt"],
            ["Diskworld (USA).nes", "Diskworld (Europe).nes"],
        ],
    )
    def test_not_disc_sets(self, names):
        from library.scanner import is_disc_set

        assert is_disc_set(names) is False

    def test_should_expand_archive_uses_the_same_rule(self):
        """Disks of one game never split by release, even without a playlist."""
        rom_files = [
            ArchiveInfo("Turrican (Europe) (Disk 1 of 2).adf", 1),
            ArchiveInfo("Turrican (USA) (Disk 2 of 2).adf", 1),
        ]
        assert should_expand_archive(rom_files) is False


class TestSelectArchiveImports:
    """Which members of a regular archive get ROM records."""

    @staticmethod
    def select(names: list[str], system=None) -> tuple[list[str], bool]:
        from library.scanner import ArchiveMember, select_archive_imports

        system = system or MagicMock(archive_as_rom=False)
        imports, expanded = select_archive_imports(
            [ArchiveMember(ArchiveInfo(name, 1000), system) for name in names]
        )
        return [member.item.name for member in imports], expanded

    def test_goodmerge_pack_keeps_one_preferred_dump_per_variant(self):
        """Bad, hacked and trained dumps never join the verified dump."""
        imports, expanded = self.select(
            [
                "Contra (U) [b1].nes",
                "Contra (U) [h1].nes",
                "Contra (U) [!].nes",
                "Contra (U) [t1].nes",
                "Contra (J).nes",
            ]
        )
        assert expanded is True
        assert imports == ["Contra (U) [!].nes", "Contra (J).nes"]

    def test_variant_with_only_tagged_dumps_keeps_its_best(self):
        """A variant is never dropped because all its dumps carry flags."""
        imports, _ = self.select(
            ["Contra (U) [!].nes", "Contra (J) [b1].nes", "Contra (J) [h2].nes"]
        )
        assert imports == ["Contra (U) [!].nes", "Contra (J) [h2].nes"]

    def test_plain_dump_beats_alternate_and_fixed(self):
        imports, _ = self.select(
            ["Zelda (E) [a1].nes", "Zelda (E) [f1].nes", "Zelda (E).nes", "Zelda (U).nes"]
        )
        assert imports == ["Zelda (E).nes", "Zelda (U).nes"]

    def test_disks_of_each_variant_are_all_kept(self):
        """Members that differ in more than dump flags are different files;
        and disks only work together, so the archive stays whole."""
        from library.scanner import ArchiveMember, select_preferred_dumps

        names = [
            "Turrican (Europe) (Disk 1 of 2).adf",
            "Turrican (Europe) (Disk 2 of 2).adf",
            "Turrican (USA) (Disk 1 of 2).adf",
            "Turrican (USA) (Disk 2 of 2).adf",
        ]
        system = MagicMock(archive_as_rom=False)
        members = [ArchiveMember(ArchiveInfo(name, 1000), system) for name in names]
        assert [m.item.name for m in select_preferred_dumps(members)] == names
        assert self.select(names) == ([names[0]], False)

    def test_collapsed_archive_is_stood_for_by_its_preferred_dump(self):
        """One release of one game stays one ROM standing for the archive,
        and that ROM is the release's best dump, wherever it sits."""
        assert self.select(
            [
                "Contra (U) [b1].nes",
                "Contra (U) [!].nes",
                "Contra (U) [h1].nes",
                "Contra (U) [t1].nes",
            ]
        ) == (["Contra (U) [!].nes"], False)
        assert self.select(["Contra (U) [b1].nes", "Contra (U) [a1].nes"]) == (
            ["Contra (U) [a1].nes"],
            False,
        )

    def test_disc_set_is_stood_for_by_its_first_member(self):
        """A disc game is all its files; its first member stands for it."""
        assert self.select(["Wild Arms (USA).cue", "Wild Arms.bin"]) == (
            ["Wild Arms (USA).cue"],
            False,
        )
        assert self.select(
            ["Game (USA) (Disc 1) [b1].chd", "Game (USA) (Disc 2).chd"]
        ) == (["Game (USA) (Disc 1) [b1].chd"], False)

    def test_empty(self):
        assert self.select([]) == ([], False)


@pytest.mark.django_db(transaction=True)
def test_scan_queues_metadata_after_rom_creation(tmp_path, gba_system, monkeypatch):
    """A metadata merge cannot delete the ROMSet before its ROM is inserted."""
    from library.merge import merge_games
    from library.models import Game, ROM, ROMSet
    from library.scanner import scan_directory

    canonical = Game.objects.create(name="Canonical Game", system=gba_system)
    canonical_set = ROMSet.objects.create(game=canonical, source_path=str(tmp_path))
    rom_path = tmp_path / "Duplicate Game.gba"
    rom_path.write_bytes(b"rom")

    def merge_immediately(game, use_hasheous, fetch_metadata):
        merge_games(canonical, game)
        return False, True

    monkeypatch.setattr("library.tasks.queue_game_followup", merge_immediately)

    result = scan_directory(str(tmp_path), fetch_metadata=True)

    assert result["added"] == 1
    assert ROM.objects.get(file_path=str(rom_path)).rom_set_id == canonical_set.pk


@pytest.mark.django_db
def test_scan_accepts_long_revision(tmp_path, gba_system):
    """TOSEC revision tags longer than 50 characters must still scan."""
    from library.models import ROM
    from library.scanner import scan_directory

    revision = f"Rev {'A' * 60}"
    rom_path = tmp_path / f"Long Revision ({revision}).gba"
    rom_path.write_bytes(b"rom")

    result = scan_directory(str(tmp_path), use_hasheous=False, fetch_metadata=False)

    assert result["added"] == 1
    assert ROM.objects.get(file_path=str(rom_path)).rom_set.revision == revision


@pytest.mark.django_db(transaction=True)
def test_scan_continues_after_file_database_error(tmp_path, gba_system, monkeypatch):
    """One invalid ROM must not abort the remaining directory scan."""
    from library import scanner
    from library.models import Game, ROM

    bad_path = tmp_path / "Bad.gba"
    good_path = tmp_path / "Good.gba"
    bad_path.write_bytes(b"bad")
    good_path.write_bytes(b"good")
    parse_rom_filename = scanner.parse_rom_filename

    def parse_with_invalid_revision(filename, arcade=False):
        parsed = parse_rom_filename(filename, arcade=arcade)
        if filename == bad_path.name:
            parsed["revision"] = "A" * 101
        return parsed

    monkeypatch.setattr(scanner, "parse_rom_filename", parse_with_invalid_revision)

    result = scanner.scan_directory(str(tmp_path), fetch_metadata=False)

    assert result["added"] == 1
    assert ROM.objects.filter(file_path=str(good_path)).exists()
    assert not Game.objects.filter(name="Bad").exists()
    assert any(str(bad_path) in error for error in result["errors"])


@pytest.mark.django_db(transaction=True)
def test_scan_survives_concurrent_merge_of_selected_game(
    tmp_path, gba_system, monkeypatch
):
    """A Game merged away between game selection and ROMSet creation must not fail the import."""
    import threading
    import zipfile

    from django.db import connection

    from library import scanner
    from library.merge import merge_games
    from library.models import Game, ROM
    from library.scanner import scan_directory

    canonical = Game.objects.create(name="Canonical Game", system=gba_system)
    duplicate = Game.objects.create(name="Duplicate Game", system=gba_system)
    zip_path = tmp_path / "Duplicate Game.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Duplicate Game.gba", b"rom data")

    selected = threading.Event()
    merged = threading.Event()
    merge_errors: list[BaseException] = []

    def merge_in_other_connection():
        """Merge away the selected Game on a separate database connection."""
        try:
            if not selected.wait(timeout=30):
                raise RuntimeError("scan never selected the duplicate game")
            merge_games(canonical, duplicate)
        except BaseException as exc:  # captured below so failures cannot pass silently
            merge_errors.append(exc)
        finally:
            merged.set()
            connection.close()

    real_find_existing_game = scanner.find_existing_game

    def find_then_pause(*args, **kwargs):
        """Pause after the duplicate is selected, before the scanner uses it."""
        game = real_find_existing_game(*args, **kwargs)
        if game is not None and game.pk == duplicate.pk:
            selected.set()
            merged.wait(timeout=30)
        return game

    monkeypatch.setattr(scanner, "find_existing_game", find_then_pause)

    merger = threading.Thread(target=merge_in_other_connection, name="game-merger")
    merger.start()
    try:
        result = scan_directory(str(tmp_path), use_hasheous=False, fetch_metadata=False)
    finally:
        # Never deadlock: release the merge thread if the scan died before selecting.
        selected.set()
        merger.join(timeout=30)

    assert merge_errors == []
    assert not merger.is_alive()

    assert result["added"] == 1
    assert result["errors"] == []
    rom = ROM.objects.get(archive_path=str(zip_path))
    assert rom.path_in_archive == "Duplicate Game.gba"


@pytest.mark.django_db(transaction=True)
def test_scan_holds_lock_on_reresolved_canonical_game(
    tmp_path, gba_system, monkeypatch
):
    """A Game re-resolved after the selected one was merged away must be row-locked.

    The initially selected Game is merged into a canonical Game while the scan is
    paused after selection, so re-resolution finds the canonical Game by CRC32. A
    second merge then targets that re-resolved Game before ROMSet creation: if the
    scanner holds its row lock, the merge blocks until the scan's ROM commits and
    then moves both ROMSets onward; if it uses the re-resolved Game unlocked, the
    merge lands first and the import breaks (or the merge sees only one ROMSet).
    """
    import threading
    import zipfile
    import zlib

    from django.db import connection

    from library import scanner
    from library.merge import merge_games
    from library.models import Game, ROM, ROMSet
    from library.scanner import scan_directory

    canonical = Game.objects.create(name="Canonical Game", system=gba_system)
    duplicate = Game.objects.create(name="Duplicate Game", system=gba_system)
    third = Game.objects.create(name="Third Game", system=gba_system)

    inner_bytes = b"re-resolve lock test rom data"
    inner_crc = f"{zlib.crc32(inner_bytes) & 0xFFFFFFFF:08x}"
    zip_path = tmp_path / "Duplicate Game.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Duplicate Game.gba", inner_bytes)

    # Seed ROM with the archive's CRC so the initial selection resolves to the
    # duplicate by hash and, after it is merged away, re-resolution resolves to
    # the canonical Game that inherited the seeded ROMSet.
    seed_romset = ROMSet.objects.create(game=duplicate, region="Seed")
    ROM.objects.create(
        rom_set=seed_romset,
        file_path="/seed/Duplicate Game.gba",
        file_name="Duplicate Game.gba",
        file_size=len(inner_bytes),
        crc32=inner_crc,
        path_in_archive="seed/Duplicate Game.gba",
    )

    selected = threading.Event()
    merged_once = threading.Event()
    re_resolved = threading.Event()
    merger_errors: list[BaseException] = []
    second_merge_summary: dict = {}

    def merge_selected_away():
        """Merge the initially selected Game into canonical on its own connection."""
        try:
            if not selected.wait(timeout=30):
                raise RuntimeError("scan never selected the duplicate game")
            merge_games(canonical, duplicate)
        except BaseException as exc:  # captured so failures cannot pass silently
            merger_errors.append(exc)
        finally:
            merged_once.set()
            connection.close()

    def merge_canonical_away():
        """Merge the re-resolved canonical Game into third once re-resolution ran."""
        try:
            if not re_resolved.wait(timeout=30):
                raise RuntimeError("scan never re-resolved to the canonical game")
            # Blocks on the scanner's row lock until the scan's ROM commits;
            # romsets_moved then counts both the seeded and the scanned ROMSet.
            second_merge_summary.update(merge_games(third, canonical))
        except BaseException as exc:  # captured so failures cannot pass silently
            merger_errors.append(exc)
        finally:
            re_resolved.set()
            connection.close()

    real_find_existing_game = scanner.find_existing_game

    def find_with_handshakes(*args, **kwargs):
        """Signal the mergers at selection and re-resolution of the same hash."""
        game = real_find_existing_game(*args, **kwargs)
        if game is not None and game.pk == duplicate.pk:
            selected.set()
            merged_once.wait(timeout=30)
        elif game is not None and game.pk == canonical.pk:
            re_resolved.set()
        return game

    monkeypatch.setattr(scanner, "find_existing_game", find_with_handshakes)

    merger1 = threading.Thread(target=merge_selected_away, name="game-merger-1")
    merger2 = threading.Thread(target=merge_canonical_away, name="game-merger-2")
    merger1.start()
    merger2.start()
    try:
        result = scan_directory(str(tmp_path), use_hasheous=False, fetch_metadata=False)
    finally:
        # Never deadlock: release the merge threads if the scan died early.
        selected.set()
        re_resolved.set()
        merger1.join(timeout=30)
        merger2.join(timeout=30)

    assert merger_errors == []
    assert not merger1.is_alive()
    assert not merger2.is_alive()

    assert result["added"] == 1
    assert result["errors"] == []

    # The second merge saw the scan's committed ROMSet (seeded + scanned = 2):
    # it could only proceed past the row lock after the scanner committed.
    assert second_merge_summary["romsets_moved"] == 2

    # The archive imported exactly once and survived both merges (moved onward).
    assert ROM.objects.filter(archive_path=str(zip_path)).count() == 1
    rom = ROM.objects.get(archive_path=str(zip_path))
    assert rom.path_in_archive == "Duplicate Game.gba"
    assert rom.rom_set.game.name == "Third Game"
    assert not Game.objects.filter(
        name__in=["Duplicate Game", "Canonical Game"], system=gba_system
    ).exists()
