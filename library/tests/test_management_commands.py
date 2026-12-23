"""Tests for the library's maintenance commands."""

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from library.management.commands import dedupe_games
from library.models import ROM, Game, MetadataBatch, MetadataJob, ROMSet, System
from library.tests.test_worker import procrastinate_job

pytestmark = pytest.mark.django_db


@pytest.fixture
def system():
    """A plain cartridge system."""
    return System.objects.create(
        name="Test System", slug="test", extensions=[".bin"], folder_names=["test"]
    )


def run(name: str, *args: str) -> str:
    """Run a management command and return its output."""
    out = StringIO()
    call_command(name, *args, stdout=out)
    return out.getvalue()


def add_rom(rom_set: ROMSet, path: str, archive: str = "", **fields) -> ROM:
    """Store a ROM the way the scanner does, loose or inside `archive`."""
    return ROM.objects.create(
        rom_set=rom_set,
        file_path=f"{archive}!{path}" if archive else path,
        file_name=path.rsplit("/", 1)[-1],
        file_size=1,
        archive_path=archive,
        path_in_archive=path if archive else "",
        **fields,
    )


def sources(game: Game) -> dict[str, set[str]]:
    """Map each of the game's ROMSet sources to its ROM paths."""
    return {
        rom_set.source_path: set(rom_set.roms.values_list("file_path", flat=True))
        for rom_set in game.rom_sets.all()
    }


class TestScan:
    """Tests for scan."""

    def test_missing_directory_is_an_error(self, tmp_path):
        """A typo must not end in 'Done!' with exit code 0."""
        with pytest.raises(CommandError, match="does not exist"):
            run("scan", str(tmp_path / "nope"))

    def test_file_is_not_a_directory(self, tmp_path):
        path = tmp_path / "game.bin"
        path.write_bytes(b"rom")
        with pytest.raises(CommandError, match="does not exist"):
            run("scan", str(path))

    def test_scans_an_existing_directory(self, tmp_path, system):
        folder = tmp_path / "test"
        folder.mkdir()
        (folder / "Game.bin").write_bytes(b"rom")
        assert "Added: 1" in run("scan", str(tmp_path))


class TestQueueCommandsCompleteBatches:
    """Failing a dead worker's last job must also finish its batch."""

    @pytest.fixture
    def batch(self, system):
        """A running batch whose only job belongs to a dead worker."""
        batch = MetadataBatch.objects.create(
            status=MetadataBatch.STATUS_RUNNING, started_at=timezone.now()
        )
        MetadataJob.objects.create(
            game=Game.objects.create(name="Game", system=system),
            batch=batch,
            status=MetadataJob.STATUS_RUNNING,
            task_id=procrastinate_job(heartbeat_age_seconds=600),
        )
        return batch

    def test_check_queue_fix_orphaned(self, batch):
        out = run("check_queue", "--fix-orphaned")
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED
        assert "Marked 1 orphaned job(s) and 1 job record(s) as failed" in out

    def test_worker_start(self, batch):
        with patch("library.management.commands.worker.call_command") as start_worker:
            run("worker", "--queues=metadata")
        batch.refresh_from_db()
        assert batch.status == MetadataBatch.STATUS_COMPLETED
        start_worker.assert_called_once()


class TestCheckQueueWatch:
    """Tests for check_queue --watch."""

    def test_writes_to_the_command_output_and_stops_cleanly(self):
        """Ctrl+C ends the watch without an error exit."""
        procrastinate_job(heartbeat_age_seconds=5)
        with patch(
            "library.management.commands.check_queue.time.sleep",
            side_effect=[None, KeyboardInterrupt],
        ):
            out = run("check_queue", "--watch")
        lines = out.splitlines()
        assert any("Jobs/sec" in line for line in lines)
        assert len([line for line in lines if line[2:3] == ":"]) == 2
        assert lines[-1] == "Stopped."


class TestRecalculateDefaults:
    """Tests for recalculate_defaults."""

    @pytest.fixture
    def game(self, system):
        """A game whose stored default is the worse of two regions."""
        game = Game.objects.create(name="Game", system=system)
        usa = ROMSet.objects.create(game=game, region="USA", source_path="/r/usa")
        japan = ROMSet.objects.create(game=game, region="Japan", source_path="/r/jp")
        add_rom(usa, "/r/usa/Game.bin")
        add_rom(japan, "/r/jp/Game.bin")
        game.default_rom_set = japan
        game.save()
        return game

    def test_updates_once_and_is_safe_to_rerun(self, game):
        assert "Updated 1 of 1 games" in run("recalculate_defaults")
        game.refresh_from_db()
        assert game.default_rom_set.region == "USA"
        assert "Updated 0 of 1 games" in run("recalculate_defaults")

    def test_clears_a_default_without_roms(self, game):
        ROM.objects.all().delete()
        assert "Updated 1 of 1 games" in run("recalculate_defaults")
        game.refresh_from_db()
        assert game.default_rom_set is None

    def test_dry_run_changes_nothing(self, game):
        out = run("recalculate_defaults", "--dry-run")
        assert "Game: Game (Japan) -> Game (USA)" in out
        assert "Would update 1 of 1 games" in out
        game.refresh_from_db()
        assert game.default_rom_set.region == "Japan"


class TestSplitRomsets:
    """Tests for split_romsets."""

    @pytest.fixture
    def game(self, system):
        return Game.objects.create(name="Game", system=system)

    def test_splits_by_source_and_is_safe_to_rerun(self, game):
        rom_set = ROMSet.objects.create(game=game, region="USA")
        add_rom(rom_set, "/a/Game.bin")
        add_rom(rom_set, "/b/Game.bin")
        add_rom(rom_set, "x/Game.bin", archive="/c/pack.zip")

        out = run("split_romsets")

        assert "Split 1 ROMSets, created 2 new ROMSets" in out
        assert sources(game) == {
            "/a": {"/a/Game.bin"},
            "/b": {"/b/Game.bin"},
            "/c/pack.zip/x": {"/c/pack.zip!x/Game.bin"},
        }
        game.refresh_from_db()
        assert game.default_rom_set is not None

        out = run("split_romsets")
        assert "Updated 0 ROMSets with source_path" in out
        assert "Split 0 ROMSets, created 0 new ROMSets" in out

    def test_keeps_the_source_the_romset_already_names(self, game):
        """Only the misplaced ROM moves, whichever sorts first."""
        rom_set = ROMSet.objects.create(game=game, source_path="/b")
        add_rom(rom_set, "/a/Alpha.bin")
        kept = add_rom(rom_set, "/b/Beta.bin")

        run("split_romsets")

        kept.refresh_from_db()
        assert kept.rom_set == rom_set
        assert sources(game) == {"/a": {"/a/Alpha.bin"}, "/b": {"/b/Beta.bin"}}

    def test_joins_an_existing_romset_for_the_source(self, game):
        """The target may exist already, e.g. after an interrupted run."""
        mixed = ROMSet.objects.create(game=game, source_path="/a")
        add_rom(mixed, "/a/Disc 1.bin")
        add_rom(mixed, "/b/Disc 2.bin")
        existing = ROMSet.objects.create(game=game, source_path="/b")
        add_rom(existing, "/b/Disc 1.bin")

        out = run("split_romsets")

        assert "created 0 new ROMSets" in out
        assert existing.roms.count() == 2
        assert game.rom_sets.count() == 2

    def test_relabelling_joins_an_existing_romset(self, game):
        """Two ROMSets of one source become one instead of colliding."""
        unlabelled = ROMSet.objects.create(game=game)
        add_rom(unlabelled, "/a/Disc 1.bin")
        existing = ROMSet.objects.create(game=game, source_path="/a")
        add_rom(existing, "/a/Disc 2.bin")
        game.default_rom_set = unlabelled
        game.save()

        run("split_romsets")

        assert sources(game) == {"/a": {"/a/Disc 1.bin", "/a/Disc 2.bin"}}
        game.refresh_from_db()
        assert game.default_rom_set == existing

    def test_archive_that_is_the_rom_keeps_its_own_source(self, game):
        """The scanner stores the archive, not its folder, as the source."""
        for name in ("garou.zip", "garou.7z"):
            path = f"/neogeo/{name}"
            add_rom(ROMSet.objects.create(game=game, source_path=path), path)

        out = run("split_romsets")

        assert "Updated 0 ROMSets with source_path" in out
        assert set(sources(game)) == {"/neogeo/garou.zip", "/neogeo/garou.7z"}

    def test_failed_split_leaves_the_romset_whole(self, game):
        rom_set = ROMSet.objects.create(game=game)
        add_rom(rom_set, "/a/Game.bin")
        add_rom(rom_set, "/b/Game.bin")

        with (
            patch(
                "library.management.commands.split_romsets.recalculate_default_romset",
                side_effect=RuntimeError("boom"),
            ),
            pytest.raises(RuntimeError),
        ):
            run("split_romsets")

        assert sources(game) == {"": {"/a/Game.bin", "/b/Game.bin"}}

    def test_dry_run_changes_nothing(self, game):
        rom_set = ROMSet.objects.create(game=game)
        add_rom(rom_set, "/a/Game.bin")
        add_rom(rom_set, "/b/Game.bin")

        out = run("split_romsets", "--dry-run")

        assert "Would split 1 ROMSets with mixed sources" in out
        assert sources(game) == {"": {"/a/Game.bin", "/b/Game.bin"}}


class TestDedupeGames:
    """Tests for dedupe_games."""

    def test_merges_and_is_safe_to_rerun(self, system):
        for name in ("Galaga", "GALAGA", "galaga"):
            Game.objects.create(name=name, system=system)

        assert "(2 games merged)" in run("dedupe_games", "--all")
        assert Game.objects.count() == 1
        assert "(0 games merged)" in run("dedupe_games", "--all")

    def test_group_members_merged_meanwhile_are_skipped(self, system):
        """Groups are computed up front; a game in two of them dies once."""
        games = [
            Game.objects.create(name=name, system=system) for name in ("A", "B", "C")
        ]
        stale_groups = [[games[0], games[1]], [games[1], games[2]]]

        with patch.object(
            dedupe_games, "find_duplicate_groups_by_name_case", return_value=stale_groups
        ):
            out = run("dedupe_games", "--by-name")

        # B went into A, so the second group has one live game left.
        assert "Processed 1 duplicate groups (1 games merged)" in out
        assert set(Game.objects.values_list("name", flat=True)) == {"A", "C"}

    def test_canonical_game_is_chosen_from_current_data(self, system):
        """A metadata job may identify a game after the groups were built."""
        stale = [Game.objects.create(name=name, system=system) for name in ("a", "A")]
        Game.objects.filter(pk=stale[1].pk).update(screenscraper_id=42)

        with patch.object(
            dedupe_games, "find_duplicate_groups_by_name_case", return_value=[stale]
        ):
            out = run("dedupe_games", "--by-name")

        assert f"Canonical: A (pk={stale[1].pk})" in out
        assert Game.objects.get().pk == stale[1].pk


class TestBackfillSwitchContentTypes:
    """Tests for backfill_switch_content_types."""

    @pytest.fixture
    def rom_set(self):
        switch = System.objects.create(
            name="Nintendo Switch",
            slug="switch",
            extensions=[".nsp"],
            folder_names=["switch"],
        )
        game = Game.objects.create(name="Game", system=switch)
        return ROMSet.objects.create(game=game)

    def test_reads_the_title_id_from_the_archive_member(self, rom_set):
        """A one-game archive stores the archive's name as the file name."""
        rom = add_rom(
            rom_set, "Game [0100000000010800].nsp", archive="/switch/Game update.zip"
        )
        rom.file_name = "Game update.zip"
        rom.save()

        assert "Updated 1 ROMs" in run("backfill_switch_content_types")

        rom.refresh_from_db()
        assert (rom.switch_title_id, rom.content_type) == ("0100000000010800", "update")

    def test_loose_file_and_rerun(self, rom_set):
        rom = add_rom(rom_set, "/switch/Game [0100000000010000].nsp")
        add_rom(rom_set, "/switch/Homebrew.nsp")

        out = run("backfill_switch_content_types")
        assert "Updated 1 ROMs, skipped 1 (no Title ID)" in out
        rom.refresh_from_db()
        assert rom.content_type == "base"
        assert "Updated 0 ROMs" in run("backfill_switch_content_types")
