"""Tests for game deduplication and merge functionality."""

from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from library.merge import (
    find_duplicate_groups_by_hash,
    find_duplicate_groups_by_name_case,
    find_duplicate_groups_by_screenscraper_id,
    find_existing_game,
    merge_duplicate_group,
    merge_games,
    select_canonical_game,
)
from library.models import (
    Game,
    GameImage,
    MetadataBatch,
    MetadataJob,
    ROM,
    ROMSet,
    System,
)
from library.system_loader import sync_systems
from romcollections.models import Collection, CollectionEntry


class TestFindExistingGame(TestCase):
    """Tests for find_existing_game function."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        self.system = System.objects.get(slug="arcade")
        # Clean up
        Game.objects.all().delete()

    def test_find_by_case_insensitive_name(self):
        """Should find game by case-insensitive name match."""
        game = Game.objects.create(name="Galaga", system=self.system)

        # Should find with different case
        found = find_existing_game(name="galaga", system=self.system)
        assert found is not None
        assert found.pk == game.pk

        found = find_existing_game(name="GALAGA", system=self.system)
        assert found is not None
        assert found.pk == game.pk

    def test_find_by_screenscraper_id(self):
        """Should find game by screenscraper_id."""
        game = Game.objects.create(
            name="Galaga", system=self.system, screenscraper_id=41331
        )

        # Should find by screenscraper_id even with different name
        found = find_existing_game(
            name="Different Name", system=self.system, screenscraper_id=41331
        )
        assert found is not None
        assert found.pk == game.pk

    def test_find_by_crc32(self):
        """Should find game by ROM CRC32 hash."""
        game = Game.objects.create(name="Galaga", system=self.system)
        romset = ROMSet.objects.create(game=game, region="World")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/galaga.zip",
            file_name="galaga.zip",
            file_size=1000,
            crc32="12345678",
        )

        # Should find by CRC32 even with different name
        found = find_existing_game(
            name="Different Name", system=self.system, crc32="12345678"
        )
        assert found is not None
        assert found.pk == game.pk

    def test_find_by_sha1(self):
        """Should find game by ROM SHA1 hash."""
        game = Game.objects.create(name="Galaga", system=self.system)
        romset = ROMSet.objects.create(game=game, region="World")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/galaga.chd",
            file_name="galaga.chd",
            file_size=1000,
            sha1="abcdef1234567890abcdef1234567890abcdef12",
        )

        # Should find by SHA1 even with different name
        found = find_existing_game(
            name="Different Name",
            system=self.system,
            sha1="abcdef1234567890abcdef1234567890abcdef12",
        )
        assert found is not None
        assert found.pk == game.pk

    def test_no_match_returns_none(self):
        """Should return None when no match found."""
        found = find_existing_game(name="NonExistent", system=self.system)
        assert found is None

    def test_hash_has_priority_over_name(self):
        """Hash match should take priority over name match."""
        Game.objects.create(name="Galaga", system=self.system)  # Game matched by name
        game_by_hash = Game.objects.create(name="Other Game", system=self.system)
        romset = ROMSet.objects.create(game=game_by_hash, region="World")
        ROM.objects.create(
            rom_set=romset,
            file_path="/test/other.zip",
            file_name="other.zip",
            file_size=1000,
            crc32="12345678",
        )

        # Should find by hash, not by name
        found = find_existing_game(name="Galaga", system=self.system, crc32="12345678")
        assert found is not None
        assert found.pk == game_by_hash.pk


class TestSelectCanonicalGame(TestCase):
    """Tests for select_canonical_game function."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        self.system = System.objects.get(slug="arcade")
        self.gba = System.objects.get(slug="gba")
        Game.objects.all().delete()

    def test_prefers_game_with_screenscraper_id(self):
        """Should prefer game with screenscraper_id set."""
        # Use different systems to avoid unique constraint
        game_without_id = Game.objects.create(name="Galaga", system=self.system)
        game_with_id = Game.objects.create(
            name="Galaga", system=self.gba, screenscraper_id=41331
        )

        canonical = select_canonical_game([game_without_id, game_with_id])
        assert canonical.pk == game_with_id.pk

    def test_prefers_game_with_metadata(self):
        """Should prefer game with metadata_updated_at set."""
        from django.utils import timezone

        # Use different systems to avoid unique constraint
        game_without_meta = Game.objects.create(name="Galaga", system=self.system)
        game_with_meta = Game.objects.create(
            name="Galaga", system=self.gba, metadata_updated_at=timezone.now()
        )

        canonical = select_canonical_game([game_without_meta, game_with_meta])
        assert canonical.pk == game_with_meta.pk

    def test_prefers_lower_pk_as_tiebreaker(self):
        """Should prefer lower pk when all else is equal."""
        # Use different names to avoid unique constraint
        game1 = Game.objects.create(name="Galaga", system=self.system)
        game2 = Game.objects.create(name="Pac-Man", system=self.system)

        canonical = select_canonical_game([game2, game1])
        assert canonical.pk == game1.pk


class TestMergeGames(TestCase):
    """Tests for merge_games function."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        self.system = System.objects.get(slug="arcade")
        Game.objects.all().delete()

    def test_merge_moves_romsets(self):
        """Should move ROMSets from duplicate to canonical."""
        # Use different names to avoid unique constraint
        canonical = Game.objects.create(name="Galaga", system=self.system)
        duplicate = Game.objects.create(name="Galaga Variant", system=self.system)

        # Add ROMSet to duplicate
        dup_romset = ROMSet.objects.create(game=duplicate, region="USA")
        ROM.objects.create(
            rom_set=dup_romset,
            file_path="/test/galaga_usa.zip",
            file_name="galaga_usa.zip",
            file_size=1000,
        )

        summary = merge_games(canonical, duplicate)

        # Duplicate should be deleted
        assert not Game.objects.filter(pk=duplicate.pk).exists()

        # ROMSet should be moved to canonical
        assert canonical.rom_sets.count() == 1
        assert canonical.rom_sets.first().region == "USA"

        # Summary should reflect the merge
        assert summary["romsets_moved"] == 1

    def test_merge_handles_romset_collision(self):
        """Copies of one dump (same CRC) in colliding ROMSets fold into one."""
        # Use different names to avoid unique constraint
        canonical = Game.objects.create(name="Galaga", system=self.system)
        duplicate = Game.objects.create(name="Galaga Variant", system=self.system)

        # Both have USA ROMSet
        can_romset = ROMSet.objects.create(game=canonical, region="USA")
        ROM.objects.create(
            rom_set=can_romset,
            file_path="/test/galaga1.zip",
            file_name="galaga1.zip",
            file_size=1000,
            crc32="1234abcd",
        )

        dup_romset = ROMSet.objects.create(game=duplicate, region="USA")
        ROM.objects.create(
            rom_set=dup_romset,
            file_path="/test/galaga2.zip",
            file_name="galaga2.zip",
            file_size=1000,
            crc32="1234abcd",
        )

        merge_games(canonical, duplicate)

        # Should only have one ROMSet
        assert canonical.rom_sets.count() == 1

        # Both ROMs should be in the canonical ROMSet
        assert canonical.rom_sets.first().roms.count() == 2

    def test_merge_keeps_different_dumps_of_one_folder_apart(self):
        """E2E-3: two games of one region and folder merged by the user keep
        one dump per ROMSet, so a download never bundles both."""
        nes = System.objects.get(slug="nes")
        canonical = Game.objects.create(name="Test Game 002", system=nes)
        duplicate = Game.objects.create(name="Test Game 003", system=nes)
        for game, crc in ((canonical, "00000002"), (duplicate, "00000003")):
            rom_set = ROMSet.objects.create(
                game=game, region="USA", source_path="/roms/nes"
            )
            ROM.objects.create(
                rom_set=rom_set,
                file_path=f"/roms/nes/{game.name} (USA).nes",
                file_name=f"{game.name} (USA).nes",
                file_size=1000,
                crc32=crc,
            )
            game.default_rom_set = rom_set
            game.save()

        merge_games(canonical, duplicate)

        sets = {
            rom_set.revision: [rom.crc32 for rom in rom_set.roms.all()]
            for rom_set in canonical.rom_sets.all()
        }
        assert sets == {"": ["00000002"], "(merged)": ["00000003"]}

    def test_merge_without_hashes_keeps_dumps_apart(self):
        """Files with no hash evidence are different dumps; a third merge
        gets its own unique revision."""
        canonical = Game.objects.create(name="Galaga", system=self.system)
        for index in range(3):
            game = canonical if index == 0 else Game.objects.create(
                name=f"Galaga {index}", system=self.system
            )
            rom_set = ROMSet.objects.create(game=game, region="USA", revision="Rev 1")
            ROM.objects.create(
                rom_set=rom_set,
                file_path=f"/test/galaga{index}.zip",
                file_name=f"galaga{index}.zip",
                file_size=1000,
            )
            if game != canonical:
                merge_games(canonical, game)

        revisions = sorted(canonical.rom_sets.values_list("revision", flat=True))
        assert revisions == ["Rev 1", "Rev 1 (merged)", "Rev 1 (merged) 2"]
        assert all(rs.roms.count() == 1 for rs in canonical.rom_sets.all())

    def test_merge_folds_other_discs_into_the_disc_set(self):
        """Discs of one game split into two games become one set again."""
        psx = System.objects.get(slug="ps1")
        canonical = Game.objects.create(name="Final Fantasy VII", system=psx)
        duplicate = Game.objects.create(name="Final Fantasy VII Disc 2", system=psx)
        for game, disc, crc in ((canonical, 1, "aaaa0001"), (duplicate, 2, "aaaa0002")):
            rom_set = ROMSet.objects.create(
                game=game, region="USA", source_path="/roms/psx"
            )
            ROM.objects.create(
                rom_set=rom_set,
                file_path=f"/roms/psx/FF7 (USA) (Disc {disc}).chd",
                file_name=f"FF7 (USA) (Disc {disc}).chd",
                file_size=1000,
                crc32=crc,
                disc=disc,
            )

        merge_games(canonical, duplicate)

        assert canonical.rom_sets.count() == 1
        assert sorted(canonical.rom_sets.get().roms.values_list("disc", flat=True)) == [
            1,
            2,
        ]

    def test_merge_keeps_a_second_copy_of_a_disc_apart(self):
        """Another dump of a disc the set already has is not part of it."""
        psx = System.objects.get(slug="ps1")
        canonical = Game.objects.create(name="Final Fantasy VII", system=psx)
        duplicate = Game.objects.create(name="Final Fantasy VII Alt", system=psx)
        for game, crc in ((canonical, "aaaa0001"), (duplicate, "bbbb0001")):
            rom_set = ROMSet.objects.create(
                game=game, region="USA", source_path="/roms/psx"
            )
            ROM.objects.create(
                rom_set=rom_set,
                file_path=f"/roms/psx/{game.name} (Disc 1).chd",
                file_name=f"{game.name} (Disc 1).chd",
                file_size=1000,
                crc32=crc,
                disc=1,
            )

        merge_games(canonical, duplicate)

        assert canonical.rom_sets.count() == 2

    def test_merge_copies_missing_description(self):
        """Should copy description from duplicate if canonical is missing it."""
        # Use different names to avoid unique constraint
        canonical = Game.objects.create(name="Galaga", system=self.system)
        duplicate = Game.objects.create(
            name="Galaga Variant",
            system=self.system,
            description="Classic arcade game",
            developer="Namco",
        )

        merge_games(canonical, duplicate)

        canonical.refresh_from_db()
        assert canonical.description == "Classic arcade game"
        assert canonical.developer == "Namco"

    def test_merge_does_not_overwrite_existing_description(self):
        """Should not overwrite existing description on canonical."""
        # Use different names to avoid unique constraint
        canonical = Game.objects.create(
            name="Galaga", system=self.system, description="Original description"
        )
        duplicate = Game.objects.create(
            name="Galaga Variant",
            system=self.system,
            description="Different description",
        )

        merge_games(canonical, duplicate)

        canonical.refresh_from_db()
        assert canonical.description == "Original description"  # Not overwritten

    def test_cannot_merge_game_with_itself(self):
        """Should raise error when trying to merge game with itself."""
        game = Game.objects.create(name="Galaga", system=self.system)

        with pytest.raises(ValueError, match="Cannot merge a game with itself"):
            merge_games(game, game)

    def test_cannot_merge_games_from_different_systems(self):
        """Should raise error when merging games from different systems."""
        arcade = self.system
        gba = System.objects.get(slug="gba")

        game1 = Game.objects.create(name="Galaga", system=arcade)
        game2 = Game.objects.create(name="Galaga", system=gba)

        with pytest.raises(
            ValueError, match="Cannot merge games from different systems"
        ):
            merge_games(game1, game2)


class TestMergeDefaultRomset(TestCase):
    """Tests for default ROMSet recalculation after merge."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        self.system = System.objects.get(slug="arcade")
        Game.objects.all().delete()

    def test_merge_recalculates_default_romset(self):
        """Should recalculate default ROMSet to highest-scoring after merge."""
        # Create canonical game with Europe ROMSet (lower priority)
        canonical = Game.objects.create(name="Test Game", system=self.system)
        europe_romset = ROMSet.objects.create(game=canonical, region="Europe")
        ROM.objects.create(
            rom_set=europe_romset,
            file_path="/test/game_eur.zip",
            file_name="game_eur.zip",
            file_size=1000,
        )
        # Set Europe as default initially
        canonical.default_rom_set = europe_romset
        canonical.save()

        # Create duplicate game with USA ROMSet (higher priority)
        duplicate = Game.objects.create(name="Test Game Variant", system=self.system)
        usa_romset = ROMSet.objects.create(game=duplicate, region="USA")
        ROM.objects.create(
            rom_set=usa_romset,
            file_path="/test/game_usa.zip",
            file_name="game_usa.zip",
            file_size=1000,
        )

        # Merge - USA should become default due to higher region priority
        merge_games(canonical, duplicate)

        canonical.refresh_from_db()
        assert canonical.default_rom_set is not None
        assert canonical.default_rom_set.region == "USA"

    def test_merge_prefers_base_game_over_update_only(self):
        """Should prefer base game ROMSet over update-only ROMSet for Switch."""
        switch = System.objects.get(slug="switch")

        # Create canonical game with base game ROMSet
        canonical = Game.objects.create(name="Switch Game", system=switch)
        base_romset = ROMSet.objects.create(game=canonical, region="USA")
        ROM.objects.create(
            rom_set=base_romset,
            file_path="/test/game_base.nsp",
            file_name="game_base.nsp",
            file_size=1000,
            content_type="base",
        )
        canonical.default_rom_set = base_romset
        canonical.save()

        # Create duplicate game with update-only ROMSet
        duplicate = Game.objects.create(name="Switch Game Variant", system=switch)
        update_romset = ROMSet.objects.create(game=duplicate, region="USA")
        ROM.objects.create(
            rom_set=update_romset,
            file_path="/test/game_update.nsp",
            file_name="game_update.nsp",
            file_size=500,
            content_type="update",
        )

        # Merge - base game should remain default
        merge_games(canonical, duplicate)

        canonical.refresh_from_db()
        assert canonical.default_rom_set is not None
        assert canonical.default_rom_set.region == "USA"
        # Verify it's the base ROMSet, not the update one
        content_types = set(canonical.default_rom_set.roms.values_list("content_type", flat=True))
        assert "base" in content_types

    def test_merge_keeps_base_and_update_romsets_separate(self):
        """Should keep base game and update ROMSets as separate entities after merge."""
        switch = System.objects.get(slug="switch")

        # Create canonical game with base game ROMSet
        canonical = Game.objects.create(name="Switch Game", system=switch)
        base_romset = ROMSet.objects.create(game=canonical, region="USA")
        ROM.objects.create(
            rom_set=base_romset,
            file_path="/test/game_base.nsp",
            file_name="game_base.nsp",
            file_size=1000,
            content_type="base",
        )
        canonical.default_rom_set = base_romset
        canonical.save()

        # Create duplicate game with update-only ROMSet (same region/revision)
        duplicate = Game.objects.create(name="Switch Game Variant", system=switch)
        update_romset = ROMSet.objects.create(game=duplicate, region="USA")
        ROM.objects.create(
            rom_set=update_romset,
            file_path="/test/game_update.nsp",
            file_name="game_update.nsp",
            file_size=500,
            content_type="update",
        )

        # Merge - ROMSets should remain separate
        merge_games(canonical, duplicate)

        # Verify canonical has 2 ROMSets
        assert canonical.rom_sets.count() == 2

        # Verify ROMs are in separate ROMSets
        romsets = list(canonical.rom_sets.all())
        romset_content_types = []
        for rs in romsets:
            rs_types = set(rs.roms.values_list("content_type", flat=True))
            romset_content_types.append(rs_types)

        # One ROMSet should have base, the other should have update
        assert any("base" in types for types in romset_content_types)
        assert any("update" in types for types in romset_content_types)

        # Verify the base ROMSet is default (not the update one)
        canonical.refresh_from_db()
        default_content_types = set(
            canonical.default_rom_set.roms.values_list("content_type", flat=True)
        )
        assert "base" in default_content_types


class TestFindDuplicateGroups(TestCase):
    """Tests for duplicate detection functions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        self.system = System.objects.get(slug="arcade")
        Game.objects.all().delete()

    def test_find_duplicates_by_screenscraper_id_no_duplicates(self):
        """With screenscraper_id constraint, duplicates cannot be created in same system."""
        # This test verifies that the screenscraper_id constraint is working
        # We can only create one game per screenscraper_id per system
        Game.objects.create(name="Galaga", system=self.system, screenscraper_id=41331)
        Game.objects.create(name="Pac-Man", system=self.system, screenscraper_id=12345)

        # Should find no duplicates since constraint prevents them
        groups = find_duplicate_groups_by_screenscraper_id()

        assert len(groups) == 0

    def test_find_duplicates_by_name_case_no_duplicates(self):
        """With case-insensitive constraint, duplicates cannot be created."""
        # This test verifies that the case-insensitive constraint is working
        # We can only create one "Galaga" per system
        Game.objects.create(name="Galaga", system=self.system)
        Game.objects.create(name="Pac-Man", system=self.system)
        Game.objects.create(name="Donkey Kong", system=self.system)

        # Should find no duplicates since constraint prevents them
        groups = find_duplicate_groups_by_name_case()

        assert len(groups) == 0


class TestMergeIntegrityFixes(TestCase):
    """Regression tests for merge integrity, hash grouping, and cleanup."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        self.arcade = System.objects.get(slug="arcade")
        self.switch = System.objects.get(slug="switch")
        self.ps1 = System.objects.get(slug="ps1")
        Game.objects.all().delete()
        Collection.objects.all().delete()

    def test_find_existing_game_ignores_zero_crc32(self):
        """00000000 CRC32 (0-byte file) must never match an unrelated game."""
        game = Game.objects.create(name="Empty A", system=self.arcade)
        rs = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=rs,
            file_path="/test/empty_a.zip",
            file_name="empty_a.zip",
            file_size=0,
            crc32="00000000",
        )

        found = find_existing_game(
            name="Empty B", system=self.arcade, crc32="00000000"
        )
        assert found is None

    def test_select_canonical_prefers_manual_name_source(self):
        """Manual user renames must take top name_source priority."""
        filename_game = Game.objects.create(
            name="Parsed Name",
            system=self.arcade,
            name_source=Game.SOURCE_FILENAME,
        )
        nointro_game = Game.objects.create(
            name="NoIntro Name",
            system=self.arcade,
            name_source="NoIntros",
        )
        manual_game = Game.objects.create(
            name="User Custom Name",
            system=self.arcade,
            name_source=Game.SOURCE_MANUAL,
        )

        canonical = select_canonical_game([filename_game, nointro_game, manual_game])
        assert canonical.pk == manual_game.pk

    def test_merge_preserves_distinct_source_paths(self):
        """ROMSets with different source_paths must remain separate after merge."""
        canonical = Game.objects.create(name="Galaga", system=self.arcade)
        can_rs = ROMSet.objects.create(
            game=canonical, region="USA", source_path="/roms/loose"
        )
        ROM.objects.create(
            rom_set=can_rs,
            file_path="/roms/loose/galaga.zip",
            file_name="galaga.zip",
            file_size=1000,
        )

        duplicate = Game.objects.create(name="Galaga Dup", system=self.arcade)
        dup_rs = ROMSet.objects.create(
            game=duplicate, region="USA", source_path="/roms/pack.7z"
        )
        ROM.objects.create(
            rom_set=dup_rs,
            file_path="/roms/pack.7z!galaga.zip",
            file_name="galaga.zip",
            file_size=1000,
            archive_path="/roms/pack.7z",
            path_in_archive="galaga.zip",
        )

        merge_games(canonical, duplicate)

        source_paths = set(canonical.rom_sets.values_list("source_path", flat=True))
        assert source_paths == {"/roms/loose", "/roms/pack.7z"}
        assert canonical.rom_sets.count() == 2

    def test_merge_three_switch_duplicates_no_integrity_error(self):
        """Merging 3+ Switch duplicates with incompatible content types must not raise IntegrityError."""
        canonical = Game.objects.create(name="Switch Game", system=self.switch)
        base_rs = ROMSet.objects.create(
            game=canonical, region="USA", revision="v1.0", source_path="/switch"
        )
        ROM.objects.create(
            rom_set=base_rs,
            file_path="/switch/base.nsp",
            file_name="base.nsp",
            file_size=1000,
            content_type="base",
        )

        dup1 = Game.objects.create(name="Switch Game Update 1", system=self.switch)
        upd1_rs = ROMSet.objects.create(
            game=dup1, region="USA", revision="v1.0", source_path="/switch"
        )
        ROM.objects.create(
            rom_set=upd1_rs,
            file_path="/switch/upd1.nsp",
            file_name="upd1.nsp",
            file_size=500,
            content_type="update",
        )

        dup2 = Game.objects.create(name="Switch Game Update 2", system=self.switch)
        upd2_rs = ROMSet.objects.create(
            game=dup2, region="USA", revision="v1.0", source_path="/switch"
        )
        ROM.objects.create(
            rom_set=upd2_rs,
            file_path="/switch/upd2.nsp",
            file_name="upd2.nsp",
            file_size=600,
            content_type="update",
        )

        merge_games(canonical, dup1)
        merge_games(canonical, dup2)

        assert ROM.objects.filter(rom_set__game=canonical).count() == 3
        revisions = set(canonical.rom_sets.values_list("revision", flat=True))
        assert "v1.0" in revisions
        assert "v1.0 (update)" in revisions
        assert "v1.0 (update) 2" in revisions

    def test_find_duplicate_groups_by_hash_supports_sha1_and_union_find(self):
        """Should match SHA1 CHDs, ignore 00000000 CRC32, and union overlapping chains."""
        # Zero CRC32 games must NOT be grouped
        zero1 = Game.objects.create(name="Zero 1", system=self.ps1)
        zero2 = Game.objects.create(name="Zero 2", system=self.ps1)
        for idx, g in enumerate((zero1, zero2)):
            rs = ROMSet.objects.create(game=g, region="USA")
            ROM.objects.create(
                rom_set=rs,
                file_path=f"/ps1/zero{idx}.bin",
                file_name=f"zero{idx}.bin",
                file_size=0,
                crc32="00000000",
            )

        # Overlapping chain: A shares CRC1 with B, A shares CRC2 with C, C shares SHA1 with D
        game_a = Game.objects.create(name="Chain A", system=self.ps1)
        game_b = Game.objects.create(name="Chain B", system=self.ps1)
        game_c = Game.objects.create(name="Chain C", system=self.ps1)
        game_d = Game.objects.create(name="Chain D", system=self.ps1)

        rs_a = ROMSet.objects.create(game=game_a, region="USA")
        ROM.objects.create(
            rom_set=rs_a,
            file_path="/ps1/a1.bin",
            file_name="a1.bin",
            file_size=100,
            crc32="aaaa1111",
        )
        ROM.objects.create(
            rom_set=rs_a,
            file_path="/ps1/a2.bin",
            file_name="a2.bin",
            file_size=100,
            crc32="bbbb2222",
        )

        rs_b = ROMSet.objects.create(game=game_b, region="USA")
        ROM.objects.create(
            rom_set=rs_b,
            file_path="/ps1/b1.bin",
            file_name="b1.bin",
            file_size=100,
            crc32="aaaa1111",
        )

        rs_c = ROMSet.objects.create(game=game_c, region="USA")
        ROM.objects.create(
            rom_set=rs_c,
            file_path="/ps1/c1.bin",
            file_name="c1.bin",
            file_size=100,
            crc32="bbbb2222",
        )
        ROM.objects.create(
            rom_set=rs_c,
            file_path="/ps1/c2.chd",
            file_name="c2.chd",
            file_size=100,
            sha1="1234567890abcdef1234567890abcdef12345678",
        )

        rs_d = ROMSet.objects.create(game=game_d, region="USA")
        ROM.objects.create(
            rom_set=rs_d,
            file_path="/ps1/d1.chd",
            file_name="d1.chd",
            file_size=100,
            sha1="1234567890abcdef1234567890abcdef12345678",
        )

        groups = find_duplicate_groups_by_hash(system_slug="ps1")
        assert len(groups) == 1
        assert {g.pk for g in groups[0]} == {game_a.pk, game_b.pk, game_c.pk, game_d.pk}

        # Merging all returned groups must succeed with zero Game.DoesNotExist errors
        for group in groups:
            merge_duplicate_group(group)

    def test_merge_migrates_collection_entries_and_dedupes_collisions(self):
        """CollectionEntry rows referencing duplicate should migrate without IntegrityError."""
        canonical = Game.objects.create(name="Galaga", system=self.arcade)
        duplicate = Game.objects.create(name="Galaga (Alt)", system=self.arcade)

        col_migrate = Collection.objects.create(
            slug="migrate-col", name="Migrate", creator="tester"
        )
        CollectionEntry.objects.create(
            collection=col_migrate,
            game_name="galaga (alt)",
            system_slug=self.arcade.slug,
        )

        col_collide = Collection.objects.create(
            slug="collide-col", name="Collide", creator="tester"
        )
        CollectionEntry.objects.create(
            collection=col_collide,
            game_name="GALAGA",
            system_slug=self.arcade.slug,
            position=0,
        )
        CollectionEntry.objects.create(
            collection=col_collide,
            game_name="Galaga (Alt)",
            system_slug=self.arcade.slug,
            position=1,
        )

        col_other_sys = Collection.objects.create(
            slug="other-sys", name="Other", creator="tester"
        )
        CollectionEntry.objects.create(
            collection=col_other_sys,
            game_name="Galaga (Alt)",
            system_slug=self.ps1.slug,
        )

        merge_games(canonical, duplicate)

        assert list(
            col_migrate.entries.values_list("game_name", flat=True)
        ) == ["Galaga"]
        assert col_collide.entries.count() == 1
        assert col_collide.entries.first().game_name == "GALAGA"
        assert list(
            col_other_sys.entries.values_list("game_name", flat=True)
        ) == ["Galaga (Alt)"]

    def test_merge_deletes_redundant_pending_metadata_jobs(self):
        """Redundant pending jobs of the duplicate are deleted, never kept as history.

        A kept CANCELLED job would be the canonical game's newest job and hide
        it from resume_stranded_metadata once its own job fails.
        """
        # Case 1: canonical already has metadata
        can1 = Game.objects.create(
            name="With Meta",
            system=self.arcade,
            metadata_updated_at=timezone.now(),
        )
        dup1 = Game.objects.create(name="With Meta Dup", system=self.arcade)
        pending_job1 = MetadataJob.objects.create(
            game=dup1, status=MetadataJob.STATUS_PENDING
        )

        merge_games(can1, dup1)
        assert not MetadataJob.objects.filter(pk=pending_job1.pk).exists()

        # Case 2: canonical has an active running job
        can2 = Game.objects.create(name="Active Job", system=self.arcade)
        MetadataJob.objects.create(game=can2, status=MetadataJob.STATUS_RUNNING)
        dup2 = Game.objects.create(name="Active Job Dup", system=self.arcade)
        pending_job2 = MetadataJob.objects.create(
            game=dup2, status=MetadataJob.STATUS_PENDING
        )

        merge_games(can2, dup2)
        assert not MetadataJob.objects.filter(pk=pending_job2.pk).exists()

        # Case 3: canonical has neither metadata nor active job -> the oldest
        # pending job moves over; further pending jobs are redundant.
        can3 = Game.objects.create(name="Needs Meta", system=self.arcade)
        dup3 = Game.objects.create(name="Needs Meta Dup", system=self.arcade)
        pending_job3 = MetadataJob.objects.create(
            game=dup3, status=MetadataJob.STATUS_PENDING
        )
        extra_job3 = MetadataJob.objects.create(
            game=dup3, status=MetadataJob.STATUS_PENDING
        )

        merge_games(can3, dup3)
        pending_job3.refresh_from_db()
        assert pending_job3.game_id == can3.pk
        assert pending_job3.status == MetadataJob.STATUS_PENDING
        assert not MetadataJob.objects.filter(pk=extra_job3.pk).exists()

        # Case 4: the duplicate's running job moves; its pending one is redundant
        can4 = Game.objects.create(name="Dup Running", system=self.arcade)
        dup4 = Game.objects.create(name="Dup Running Dup", system=self.arcade)
        running_job4 = MetadataJob.objects.create(
            game=dup4, status=MetadataJob.STATUS_RUNNING
        )
        pending_job4 = MetadataJob.objects.create(
            game=dup4, status=MetadataJob.STATUS_PENDING
        )

        merge_games(can4, dup4)
        running_job4.refresh_from_db()
        assert running_job4.game_id == can4.pk
        assert not MetadataJob.objects.filter(pk=pending_job4.pk).exists()
        assert not MetadataJob.objects.filter(
            status=MetadataJob.STATUS_CANCELLED
        ).exists()

    def test_merge_preserves_extra_screenshots_and_unlinks_dropped_owned_images(self):
        """Extra screenshots survive; dropped downloaded/uploaded images unlink on commit, scanned never."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            can_ss = tmp_dir / "can_ss.png"
            dup_ss = tmp_dir / "dup_ss.png"
            can_cover = tmp_dir / "can_cover.png"
            dup_cover_dl = tmp_dir / "dup_cover_dl.png"
            can_mix = tmp_dir / "can_mix.png"
            dup_mix_scanned = tmp_dir / "dup_mix_scanned.png"
            can_wheel = tmp_dir / "can_wheel.png"
            dup_wheel_ul = tmp_dir / "dup_wheel_ul.png"
            for p in (
                can_ss,
                dup_ss,
                can_cover,
                dup_cover_dl,
                can_mix,
                dup_mix_scanned,
                can_wheel,
                dup_wheel_ul,
            ):
                p.write_bytes(b"img")

            canonical = Game.objects.create(name="Art Game", system=self.arcade)
            duplicate = Game.objects.create(name="Art Game Dup", system=self.arcade)

            GameImage.objects.create(
                game=canonical,
                file_path=str(can_ss),
                file_name=can_ss.name,
                image_type="screenshot",
                source="downloaded",
            )
            GameImage.objects.create(
                game=canonical,
                file_path=str(can_cover),
                file_name=can_cover.name,
                image_type="cover",
                source="downloaded",
            )
            GameImage.objects.create(
                game=canonical,
                file_path=str(can_mix),
                file_name=can_mix.name,
                image_type="mix",
                source="scanned",
            )
            GameImage.objects.create(
                game=canonical,
                file_path=str(can_wheel),
                file_name=can_wheel.name,
                image_type="wheel",
                source="uploaded",
            )

            GameImage.objects.create(
                game=duplicate,
                file_path=str(dup_ss),
                file_name=dup_ss.name,
                image_type="screenshot",
                source="downloaded",
            )
            GameImage.objects.create(
                game=duplicate,
                file_path=str(dup_cover_dl),
                file_name=dup_cover_dl.name,
                image_type="cover",
                source="downloaded",
            )
            GameImage.objects.create(
                game=duplicate,
                file_path=str(dup_mix_scanned),
                file_name=dup_mix_scanned.name,
                image_type="mix",
                source="scanned",
            )
            GameImage.objects.create(
                game=duplicate,
                file_path=str(dup_wheel_ul),
                file_name=dup_wheel_ul.name,
                image_type="wheel",
                source="uploaded",
            )

            with self.captureOnCommitCallbacks(execute=True):
                merge_games(canonical, duplicate)

            # Extra screenshot preserved
            assert canonical.images.filter(image_type="screenshot").count() == 2
            assert dup_ss.exists()
            # Dropped downloaded duplicate unlinked
            assert not dup_cover_dl.exists()
            # Dropped scanned duplicate NOT unlinked from user's ROM directory
            assert dup_mix_scanned.exists()
            # A second uploaded image is never lost: it joins the canonical game
            assert dup_wheel_ul.exists()
            assert set(
                canonical.images.filter(image_type="wheel").values_list(
                    "file_path", flat=True
                )
            ) == {str(can_wheel), str(dup_wheel_ul)}
            # Canonical images untouched
            assert can_cover.exists()
            assert can_mix.exists()
            assert can_wheel.exists()

    def test_merge_prefers_duplicates_uploaded_image_over_downloaded(self):
        """A user-uploaded cover survives a merge into a game with a downloaded one."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            can_cover_dl = tmp_dir / "can_cover_dl.png"
            dup_cover_ul = tmp_dir / "dup_cover_ul.png"
            can_wheel_scanned = tmp_dir / "can_wheel_scanned.png"
            dup_wheel_ul = tmp_dir / "dup_wheel_ul.png"
            for p in (can_cover_dl, dup_cover_ul, can_wheel_scanned, dup_wheel_ul):
                p.write_bytes(b"img")

            canonical = Game.objects.create(name="Upload Game", system=self.arcade)
            duplicate = Game.objects.create(name="Upload Game Dup", system=self.arcade)
            for game, path, image_type, source in (
                (canonical, can_cover_dl, "cover", "downloaded"),
                (duplicate, dup_cover_ul, "cover", "uploaded"),
                (canonical, can_wheel_scanned, "wheel", "scanned"),
                (duplicate, dup_wheel_ul, "wheel", "uploaded"),
            ):
                GameImage.objects.create(
                    game=game,
                    file_path=str(path),
                    file_name=path.name,
                    image_type=image_type,
                    source=source,
                )

            with self.captureOnCommitCallbacks(execute=True):
                summary = merge_games(canonical, duplicate)

            # The uploaded images win their types on the canonical game
            assert list(
                canonical.images.filter(image_type="cover").values_list(
                    "file_path", "source"
                )
            ) == [(str(dup_cover_ul), "uploaded")]
            assert list(
                canonical.images.filter(image_type="wheel").values_list(
                    "file_path", "source"
                )
            ) == [(str(dup_wheel_ul), "uploaded")]
            assert dup_cover_ul.exists()
            assert dup_wheel_ul.exists()
            # The replaced downloaded cover is cache and goes; scanned art stays on disk
            assert not can_cover_dl.exists()
            assert can_wheel_scanned.exists()
            assert summary["images_moved"] == 2
            assert summary["images_deleted"] == 2

    def test_merge_keeps_other_games_collection_entries(self):
        """Entries naming another existing game exactly are not retargeted."""
        third = Game.objects.create(name="Tetris", system=self.arcade)
        duplicate = Game.objects.create(name="TETRIS", system=self.arcade)
        canonical = Game.objects.create(name="Tetris (Tengen)", system=self.arcade)
        col = Collection.objects.create(slug="tetris-col", name="T", creator="tester")
        CollectionEntry.objects.create(
            collection=col, game_name="Tetris", system_slug=self.arcade.slug, position=0
        )
        col_dup = Collection.objects.create(
            slug="tetris-dup-col", name="TD", creator="tester"
        )
        CollectionEntry.objects.create(
            collection=col_dup,
            game_name="TETRIS",
            system_slug=self.arcade.slug,
            position=0,
        )

        merge_games(canonical, duplicate)

        assert Game.objects.filter(pk=third.pk).exists()
        assert list(col.entries.values_list("game_name", flat=True)) == ["Tetris"]
        assert list(col_dup.entries.values_list("game_name", flat=True)) == [
            "Tetris (Tengen)"
        ]

    def test_merge_clears_metadata_match_failed_when_copying_metadata(self):
        """Copying metadata_updated_at from duplicate must clear metadata_match_failed."""
        canonical = Game.objects.create(
            name="Failed Meta",
            system=self.arcade,
            metadata_match_failed=True,
        )
        now = timezone.now()
        duplicate = Game.objects.create(
            name="Good Meta",
            system=self.arcade,
            metadata_updated_at=now,
            description="Good description",
        )

        merge_games(canonical, duplicate)

        canonical.refresh_from_db()
        assert canonical.metadata_updated_at == now
        assert canonical.metadata_match_failed is False

    def test_merge_duplicate_group_returns_refreshed_canonical(self):
        """merge_duplicate_group should refresh canonical before returning."""
        canonical = Game.objects.create(
            name="Canonical",
            system=self.arcade,
            screenscraper_id=99999,
        )
        duplicate = Game.objects.create(
            name="Duplicate",
            system=self.arcade,
            description="Copied description",
        )
        dup_rs = ROMSet.objects.create(game=duplicate, region="USA")
        ROM.objects.create(
            rom_set=dup_rs,
            file_path="/roms/dup.zip",
            file_name="dup.zip",
            file_size=100,
        )

        result = merge_duplicate_group([canonical, duplicate])
        assert result is not None
        returned_canonical = result["canonical"]
        assert returned_canonical.description == "Copied description"
        assert returned_canonical.default_rom_set_id == dup_rs.pk


def _metadata_context() -> MagicMock:
    context = MagicMock()
    context.should_abort.return_value = False
    return context


@pytest.mark.django_db
class TestMergeRedundantMetadataJobs:
    """A merge drops the duplicate's redundant jobs without side effects."""

    @pytest.fixture(autouse=True)
    def _systems(self):
        sync_systems()
        self.system = System.objects.get(slug="nes")

    def test_failed_job_of_canonical_is_resumed_after_merge(self):
        """The deleted redundant job must not hide the canonical game's failure."""
        from library import tasks

        canonical = Game.objects.create(name="Kept", system=self.system)
        duplicate = Game.objects.create(name="Merged Away", system=self.system)
        kept_job = MetadataJob.objects.create(game=canonical, task_id="kept")
        MetadataJob.objects.create(game=duplicate, task_id="dup")

        merge_games(canonical, duplicate)
        MetadataJob.objects.filter(pk=kept_job.pk).update(
            status=MetadataJob.STATUS_FAILED
        )

        with (
            patch(
                "library.metadata.screenscraper.screenscraper_available",
                return_value=True,
            ),
            patch(
                "library.metadata.screenscraper.get_pause_until", return_value=None
            ),
            patch.object(tasks, "queue_game_metadata", return_value=True) as queue,
        ):
            result = tasks.resume_stranded_metadata.func(0)

        assert result == {"queued": 1}
        assert [call.args[0].pk for call in queue.call_args_list] == [canonical.pk]

    def test_deleted_batch_job_completes_batch_and_its_task_skips(
        self, django_capture_on_commit_callbacks
    ):
        """The batch finishes without the deleted job; its queued task is a no-op."""
        from library.tasks import run_metadata_job_for_game

        canonical = Game.objects.create(
            name="Has Meta", system=self.system, metadata_updated_at=timezone.now()
        )
        duplicate = Game.objects.create(name="Has Meta Dup", system=self.system)
        batch = MetadataBatch.objects.create(
            status=MetadataBatch.STATUS_RUNNING, started_at=timezone.now()
        )
        done = MetadataJob.objects.create(
            game=canonical,
            batch=batch,
            status=MetadataJob.STATUS_COMPLETED,
            matched=True,
        )
        redundant = MetadataJob.objects.create(game=duplicate, batch=batch)

        with django_capture_on_commit_callbacks(execute=True):
            merge_games(canonical, duplicate)

        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED
        assert list(batch.jobs.values_list("pk", flat=True)) == [done.pk]
        assert (batch.total_count, batch.matched_count, batch.unmatched_count) == (
            1,
            1,
            0,
        )

        result = run_metadata_job_for_game.func(_metadata_context(), redundant.pk)
        assert result == {"status": "skipped", "reason": "job_deleted"}
