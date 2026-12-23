"""Tests for multi-game download functionality."""

import json
import tempfile
import zipfile
from pathlib import Path

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from library.models import DownloadJob, Game, GameImage, ROM, ROMSet, System
from library.multidownload import (
    create_multi_game_bundle,
    get_default_romset,
)
from library.scanner import scan_directory
from library.slugs import sanitize_filename
from library.system_loader import sync_systems


FIXTURES_PATH = (
    Path(__file__).parent.parent.parent / "tests" / "fixtures" / "rom_library"
)


class TestMultiDownloadCore(TestCase):
    """Test core multidownload module functions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        ROM.objects.all().delete()
        ROMSet.objects.all().delete()
        Game.objects.all().delete()
        GameImage.objects.all().delete()
        scan_directory(str(FIXTURES_PATH))
        out_dir = tempfile.TemporaryDirectory()
        self.addCleanup(out_dir.cleanup)
        self.zip_path = Path(out_dir.name) / "bundle.zip"

    def test_create_bundle_with_multiple_games(self):
        """Test creating ZIP with multiple games."""
        games = list(Game.objects.all()[:3])
        self.assertGreaterEqual(len(games), 1, "Need at least 1 game in fixtures")

        create_multi_game_bundle(games, self.zip_path)
        self.assertTrue(self.zip_path.exists())

        # Verify ZIP contents
        with zipfile.ZipFile(self.zip_path, "r") as zf:
            names = zf.namelist()
            # Each game should have a folder
            folders = set(n.split("/")[0] for n in names if "/" in n)
            self.assertGreaterEqual(len(folders), 1)

    def test_create_bundle_empty_games_raises(self):
        """Test that empty games list raises ValueError."""
        with self.assertRaises(ValueError) as context:
            create_multi_game_bundle([], self.zip_path)
        self.assertIn("No games provided", str(context.exception))

    def test_create_bundle_no_roms_raises(self):
        """Test that games with no available ROMs raises ValueError."""
        # Create a game with no ROMs
        system = System.objects.first()
        game = Game.objects.create(name="Empty Game", system=system)

        with self.assertRaises(ValueError) as context:
            create_multi_game_bundle([game], self.zip_path)
        self.assertIn("No games have available ROMs", str(context.exception))
        self.assertFalse(self.zip_path.exists())

    def test_get_default_romset_uses_explicit_default(self):
        """Test that explicit default_rom_set is respected."""
        game = Game.objects.filter(rom_sets__roms__isnull=False).distinct().first()
        if not game or not game.rom_sets.exists():
            self.skipTest("No games with ROM sets in fixtures")

        rom_set = game.rom_sets.first()
        game.default_rom_set = rom_set
        game.save()

        result = get_default_romset(game)
        self.assertEqual(result, rom_set)

    def test_get_default_romset_falls_back_to_first(self):
        """Test that get_default_romset falls back to first available ROMSet."""
        game = Game.objects.filter(rom_sets__roms__isnull=False).distinct().first()
        if not game:
            self.skipTest("No games with ROM sets in fixtures")

        game.default_rom_set = None
        game.save()

        result = get_default_romset(game)
        self.assertIsNotNone(result)
        self.assertTrue(result.roms.exists())

    def test_sanitize_filename(self):
        """Test shared filename sanitization."""
        self.assertEqual(
            sanitize_filename("Game: Special Edition"), "Game_ Special Edition"
        )
        self.assertEqual(sanitize_filename("Game/Sequel"), "Game_Sequel")
        self.assertEqual(sanitize_filename("  Test  "), "Test")
        self.assertEqual(sanitize_filename("Game*With?Symbols"), "Game_With_Symbols")
        self.assertEqual(sanitize_filename("...Test..."), "Test")

    def test_bundle_progress_callback(self):
        """Test that progress callback is called during bundling."""
        games = list(Game.objects.all()[:2])
        if len(games) < 1:
            self.skipTest("Need at least 1 game in fixtures")

        progress_updates = []

        def track_progress(progress):
            progress_updates.append(
                {
                    "games_processed": progress.games_processed,
                    "current_game": progress.current_game,
                }
            )

        create_multi_game_bundle(games, self.zip_path, progress_callback=track_progress)
        # Should have at least one progress update
        self.assertGreater(len(progress_updates), 0)
        # Last update should have all games processed
        self.assertEqual(progress_updates[-1]["games_processed"], len(games))


class TestMultiDownloadViews(TestCase):
    """Test multi-download view functions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        ROM.objects.all().delete()
        ROMSet.objects.all().delete()
        Game.objects.all().delete()
        GameImage.objects.all().delete()
        DownloadJob.objects.all().delete()
        scan_directory(str(FIXTURES_PATH))

    def test_start_multi_download_creates_job(self):
        """Test that starting a download creates a job for multiple games."""
        client = Client()

        system = System.objects.filter(games__isnull=False).first()
        if not system:
            self.skipTest("No systems with games in fixtures")

        games = Game.objects.filter(system=system)[:2]
        if games.count() < 2:
            self.skipTest("Need at least 2 games for this test")

        game_ids = list(games.values_list("pk", flat=True))

        url = reverse("library:start_multi_download", kwargs={"slug": system.slug})
        response = client.post(
            url,
            data=json.dumps({"game_ids": game_ids}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("job_id", data)

        job = DownloadJob.objects.get(pk=data["job_id"])
        self.assertEqual(job.status, DownloadJob.STATUS_PENDING)
        self.assertEqual(sorted(job.game_ids), sorted(game_ids))
        self.assertEqual(job.system_slug, system.slug)

    def test_start_multi_download_single_game_redirects(self):
        """Test that single game selection redirects to download_game."""
        client = Client()

        system = System.objects.filter(games__isnull=False).first()
        if not system:
            self.skipTest("No systems with games in fixtures")

        game = Game.objects.filter(system=system).first()
        game_ids = [game.pk]

        url = reverse("library:start_multi_download", kwargs={"slug": system.slug})
        response = client.post(
            url,
            data=json.dumps({"game_ids": game_ids}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("redirect_url", data)
        expected_url = reverse("library:download_game", kwargs={"pk": game.pk})
        self.assertIn(expected_url, data["redirect_url"])
        # Should NOT create a DownloadJob
        self.assertEqual(DownloadJob.objects.count(), 0)

    def test_start_multi_download_invalid_json(self):
        """Test error handling for invalid JSON."""
        client = Client()

        system = System.objects.first()
        url = reverse("library:start_multi_download", kwargs={"slug": system.slug})
        response = client.post(
            url,
            data="not valid json",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_start_multi_download_no_games(self):
        """Test error handling for empty game list."""
        client = Client()

        system = System.objects.first()
        url = reverse("library:start_multi_download", kwargs={"slug": system.slug})
        response = client.post(
            url,
            data=json.dumps({"game_ids": []}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_start_multi_download_invalid_games(self):
        """Test error handling for invalid game IDs."""
        client = Client()

        system = System.objects.first()
        url = reverse("library:start_multi_download", kwargs={"slug": system.slug})
        response = client.post(
            url,
            data=json.dumps({"game_ids": [999999]}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_download_status_pending(self):
        """Test download status view for pending job."""
        client = Client()

        system = System.objects.filter(games__isnull=False).first()
        job = DownloadJob.objects.create(
            task_id="test-pending",
            status=DownloadJob.STATUS_PENDING,
            game_ids=[1, 2],
            system_slug=system.slug,
        )

        response = client.get(f"/download/status/{job.pk}/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Preparing download")

    def test_download_status_running(self):
        """Test download status view for running job."""
        client = Client()

        system = System.objects.filter(games__isnull=False).first()
        job = DownloadJob.objects.create(
            task_id="test-running",
            status=DownloadJob.STATUS_RUNNING,
            game_ids=[1, 2],
            system_slug=system.slug,
            games_total=2,
            games_processed=1,
            current_game="Test Game",
        )

        response = client.get(f"/download/status/{job.pk}/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Creating bundle")
        self.assertContains(response, "1 of 2 games")
        self.assertContains(response, "Test Game")

    def test_download_status_completed(self):
        """Test download status view for completed job."""
        import tempfile

        client = Client()

        # Create temp file to simulate completed bundle
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
            f.write(b"test content")
            temp_path = f.name

        try:
            system = System.objects.filter(games__isnull=False).first()
            job = DownloadJob.objects.create(
                task_id="test-completed",
                status=DownloadJob.STATUS_COMPLETED,
                game_ids=[1, 2],
                system_slug=system.slug,
                games_included=2,
                file_path=temp_path,
                file_name="test.zip",
                file_size=12,
            )

            response = client.get(f"/download/status/{job.pk}/")

            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Download Ready")
            self.assertContains(response, "2 games")
        finally:
            Path(temp_path).unlink(missing_ok=True)

    def test_download_status_failed(self):
        """Test download status view for failed job."""
        client = Client()

        system = System.objects.filter(games__isnull=False).first()
        job = DownloadJob.objects.create(
            task_id="test-failed",
            status=DownloadJob.STATUS_FAILED,
            game_ids=[1, 2],
            system_slug=system.slug,
            errors=["Something went wrong"],
        )

        response = client.get(f"/download/status/{job.pk}/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Download Failed")
        self.assertContains(response, "Something went wrong")

    def test_serve_download_bundle(self):
        """Test serving completed download bundle."""
        import tempfile

        client = Client()

        # Create temp file to simulate completed bundle
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as f:
            f.write(b"test zip content")
            temp_path = f.name

        try:
            system = System.objects.filter(games__isnull=False).first()
            job = DownloadJob.objects.create(
                task_id="test-serve",
                status=DownloadJob.STATUS_COMPLETED,
                game_ids=[1, 2],
                system_slug=system.slug,
                file_path=temp_path,
                file_name="test_bundle.zip",
            )

            response = client.get(f"/download/bundle/{job.pk}/")

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response["Content-Disposition"],
                'attachment; filename="test_bundle.zip"',
            )
        finally:
            Path(temp_path).unlink(missing_ok=True)

    def test_serve_download_bundle_not_ready(self):
        """Test error when trying to download incomplete bundle."""
        client = Client()

        system = System.objects.filter(games__isnull=False).first()
        job = DownloadJob.objects.create(
            task_id="test-not-ready",
            status=DownloadJob.STATUS_RUNNING,
            game_ids=[1, 2],
            system_slug=system.slug,
        )

        response = client.get(f"/download/bundle/{job.pk}/")

        self.assertEqual(response.status_code, 400)


class TestDownloadJobModel(TestCase):
    """Test DownloadJob model properties."""

    def test_progress_percent_zero_total(self):
        """Test progress_percent when games_total is 0."""
        job = DownloadJob(games_total=0, games_processed=0)
        self.assertEqual(job.progress_percent, 0)

    def test_progress_percent_partial(self):
        """Test progress_percent with partial progress."""
        job = DownloadJob(games_total=10, games_processed=5)
        self.assertEqual(job.progress_percent, 50)

    def test_progress_percent_complete(self):
        """Test progress_percent when complete."""
        job = DownloadJob(games_total=5, games_processed=5)
        self.assertEqual(job.progress_percent, 100)

    def test_is_expired_no_expiry(self):
        """Test is_expired when expires_at is None."""
        job = DownloadJob(expires_at=None)
        self.assertFalse(job.is_expired)

    def test_is_expired_future(self):
        """Test is_expired when expires_at is in the future."""
        from datetime import timedelta

        from django.utils import timezone

        job = DownloadJob(expires_at=timezone.now() + timedelta(hours=1))
        self.assertFalse(job.is_expired)

    def test_is_expired_past(self):
        """Test is_expired when expires_at is in the past."""
        from datetime import timedelta

        from django.utils import timezone

        job = DownloadJob(expires_at=timezone.now() - timedelta(hours=1))
        self.assertTrue(job.is_expired)

    def test_str(self):
        """Test string representation."""
        job = DownloadJob(game_ids=[1, 2, 3], status=DownloadJob.STATUS_PENDING)
        self.assertEqual(str(job), "Download 3 games (pending)")


class TestCreateDownloadBundleTask(TestCase):
    """Test the background task for creating download bundles."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        sync_systems()

    def setUp(self):
        ROM.objects.all().delete()
        ROMSet.objects.all().delete()
        Game.objects.all().delete()
        GameImage.objects.all().delete()
        DownloadJob.objects.all().delete()
        scan_directory(str(FIXTURES_PATH))
        bundle_dir = tempfile.TemporaryDirectory()
        self.addCleanup(bundle_dir.cleanup)
        self.enterContext(override_settings(DOWNLOAD_BUNDLE_DIR=bundle_dir.name))

    def test_task_creates_bundle(self):
        """Test that the task creates a bundle successfully."""
        from library.tasks import create_download_bundle

        system = System.objects.filter(games__isnull=False).first()
        games = Game.objects.filter(system=system)[:2]
        game_ids = list(games.values_list("pk", flat=True))

        job = DownloadJob.objects.create(
            task_id="test-task",
            status=DownloadJob.STATUS_PENDING,
            game_ids=game_ids,
            system_slug=system.slug,
        )

        # Call the task function directly
        create_download_bundle.func(job.pk)

        # Refresh from database
        job.refresh_from_db()

        self.assertEqual(job.status, DownloadJob.STATUS_COMPLETED)
        self.assertTrue(Path(job.file_path).exists())
        self.assertIsNotNone(job.expires_at)
        self.assertGreater(job.file_size, 0)
        # Filename should include timestamp: {system_slug}_yyyy-mm-dd-hh-mm.zip
        self.assertRegex(
            job.file_name,
            rf"{system.slug}_\d{{4}}-\d{{2}}-\d{{2}}-\d{{2}}-\d{{2}}\.zip",
        )

    def test_task_handles_error(self):
        """Test that the task handles errors gracefully."""
        from library.tasks import create_download_bundle

        # Create job with invalid game IDs
        job = DownloadJob.objects.create(
            task_id="test-error",
            status=DownloadJob.STATUS_PENDING,
            game_ids=[999999],  # Non-existent game
            system_slug="test",
        )

        # Call the task function directly
        try:
            create_download_bundle.func(job.pk)
        except Exception:
            pass  # Expected to raise

        # Refresh from database
        job.refresh_from_db()

        self.assertEqual(job.status, DownloadJob.STATUS_FAILED)
        self.assertGreater(len(job.errors), 0)


class TestMultiDownloadAuditFixes(TestCase):
    """Regression tests for multidownload and create_download_bundle fixes."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp_path = Path(self.tmpdir.name)
        bundle_dir = self.tmp_path / "bundles"
        bundle_dir.mkdir()
        self.enterContext(override_settings(DOWNLOAD_BUNDLE_DIR=str(bundle_dir)))
        self.bundle_dir = bundle_dir

        self.gba = System.objects.create(
            name="GBA Test",
            slug="gba-md",
            extensions=[".gba", ".p8.png"],
            folder_names=["GBA"],
        )
        self.snes = System.objects.create(
            name="SNES Test",
            slug="snes-md",
            extensions=[".sfc"],
            folder_names=["SNES"],
        )

    def _make_game(
        self, system, name, filename, content=b"romdata", region="USA", disc=None
    ):
        game = Game.objects.create(name=name, system=system)
        rs = ROMSet.objects.create(game=game, region=region)
        rom_path = self.tmp_path / f"{game.pk}_{filename}"
        if content is not None:
            rom_path.write_bytes(content)
        ROM.objects.create(
            rom_set=rs,
            file_path=str(rom_path),
            file_name=filename,
            file_size=len(content) if content is not None else 10,
            disc=disc,
        )
        game.default_rom_set = rs
        game.save(update_fields=["default_rom_set"])
        return game, rs, rom_path

    def test_download_job_respects_explicit_rom_set(self):
        from library.tasks import create_download_bundle

        game = Game.objects.create(name="Chrono", system=self.gba)
        rs_usa = ROMSet.objects.create(game=game, region="USA")
        f_usa = self.tmp_path / "Chrono (USA).gba"
        f_usa.write_bytes(b"usa")
        ROM.objects.create(
            rom_set=rs_usa, file_path=str(f_usa), file_name=f_usa.name, file_size=3
        )
        rs_jp = ROMSet.objects.create(game=game, region="Japan")
        f_jp = self.tmp_path / "Chrono (Japan).gba"
        f_jp.write_bytes(b"japan")
        ROM.objects.create(
            rom_set=rs_jp, file_path=str(f_jp), file_name=f_jp.name, file_size=5
        )
        game.default_rom_set = rs_usa
        game.save(update_fields=["default_rom_set"])

        job = DownloadJob.objects.create(
            task_id="romset-job",
            game_ids=[game.pk],
            system_slug=self.gba.slug,
            rom_set=rs_jp,
        )
        create_download_bundle.func(job.pk)
        job.refresh_from_db()

        assert job.status == DownloadJob.STATUS_COMPLETED
        assert job.games_included == 1
        assert job.games_failed == 0
        with zipfile.ZipFile(job.file_path) as zf:
            assert zf.namelist() == ["Chrono/Chrono (Japan).gba"]
            assert zf.read("Chrono/Chrono (Japan).gba") == b"japan"

    def test_missing_file_sets_exact_games_included_failed_and_errors(self):
        from library.tasks import create_download_bundle

        g_ok, _, _ = self._make_game(self.gba, "Good Game", "good.gba", b"good")
        g_missing, _, _ = self._make_game(
            self.gba, "Missing Game", "missing.gba", content=None
        )

        job = DownloadJob.objects.create(
            task_id="missing-job",
            game_ids=[g_ok.pk, g_missing.pk],
            system_slug=self.gba.slug,
        )
        create_download_bundle.func(job.pk)
        job.refresh_from_db()

        assert job.status == DownloadJob.STATUS_COMPLETED
        assert job.games_included == 1
        assert job.games_failed == 1
        assert len(job.errors) == 1
        assert "Missing Game" in job.errors[0]

    def test_download_bundle_failure_preserves_progress_counters(self):
        from unittest.mock import patch
        from library.tasks import create_download_bundle

        g1, _, _ = self._make_game(self.gba, "Game 1", "g1.gba", b"12345")
        job = DownloadJob.objects.create(
            task_id="fail-progress",
            game_ids=[g1.pk],
            system_slug=self.gba.slug,
        )

        def fail_after_progress(games, zip_path, progress_callback=None, **kwargs):
            from library.multidownload import BundleProgress

            if progress_callback:
                progress_callback(
                    BundleProgress(
                        total_games=1,
                        games_processed=1,
                        current_game="Game 1",
                        bytes_written=999,
                    )
                )
            raise RuntimeError("disk full")

        with patch(
            "library.tasks.create_multi_game_bundle", side_effect=fail_after_progress
        ):
            with self.assertRaises(RuntimeError):
                create_download_bundle.func(job.pk)

        job.refresh_from_db()
        assert job.status == DownloadJob.STATUS_FAILED
        assert job.games_processed == 1
        assert job.bytes_written == 999

    def test_iter_romset_files_avoids_disc_duplication_and_handles_compound_ext(
        self,
    ):
        from library.multidownload import iter_romset_files

        _, rs1, _ = self._make_game(
            self.gba, "FF7", "FF7 (USA) (Disc 1).gba", b"d1", disc=1
        )
        _, rs2, _ = self._make_game(self.gba, "Pico", "Cart.p8.png", b"p8", disc=1)

        assert [name for name, _ in iter_romset_files(rs1)] == [
            "FF7 (USA) (Disc 1).gba"
        ]
        assert [name for name, _ in iter_romset_files(rs2)] == ["Cart (Disc 1).p8.png"]

    def test_multi_system_bundle_includes_system_slug_folder(self):
        g_gba, _, _ = self._make_game(self.gba, "Mario", "mario.gba", b"gba-mario")
        g_snes, _, _ = self._make_game(self.snes, "Mario", "mario.sfc", b"snes-mario")
        zip_path = self.tmp_path / "multi_sys.zip"

        create_multi_game_bundle([g_gba, g_snes], zip_path)
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            assert "gba-md/Mario/mario.gba" in names
            assert "snes-md/Mario/mario.sfc" in names

    def test_multi_game_bundle_deduplicates_colliding_paths_and_converts_jpg_to_png(
        self,
    ):
        import io
        import warnings
        from PIL import Image
        from devices.models import Device

        device = Device.objects.create(
            name="RG35XX",
            slug="rg35xx-md",
            root_path="Roms/",
            include_images=True,
            image_type="cover",
            image_path_template="Imgs/{system}/{romname}.png",
            image_max_width=64,
        )
        g1, _, _ = self._make_game(self.gba, "Game: One", "same:name.gba", b"one")
        g2, _, _ = self._make_game(self.gba, "Game: Two", "same:name.gba", b"two")

        # Give g1 a JPEG cover while device template expects .png
        jpg_path = self.tmp_path / "cover.jpg"
        buf = io.BytesIO()
        Image.new("RGB", (100, 100), color="blue").save(buf, format="JPEG")
        jpg_path.write_bytes(buf.getvalue())
        GameImage.objects.create(
            game=g1,
            file_path=str(jpg_path),
            file_name="cover.jpg",
            image_type="cover",
        )

        zip_path = self.tmp_path / "device_bundle.zip"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            create_multi_game_bundle([g1, g2], zip_path, device_id=device.pk)

        dup_warnings = [w for w in caught if "Duplicate name" in str(w.message)]
        assert dup_warnings == []

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            assert len(names) == len(set(names))
            rom_names = [n for n in names if n.startswith("Roms/")]
            assert len(rom_names) == 2
            assert {zf.read(n) for n in rom_names} == {b"one", b"two"}
            # Sanitized ROM name matches sanitized image path, and bytes are PNG!
            assert "Roms/GBA-MD/same_name.gba" in rom_names
            img_name = "Imgs/GBA-MD/same_name.png"
            assert img_name in names
            img = Image.open(io.BytesIO(zf.read(img_name)))
            assert img.format == "PNG"
            assert img.width == 64

    def test_get_default_romset_uses_explicit_default_and_bundle_calls_once_per_game(
        self,
    ):
        from unittest.mock import patch
        from library import multidownload

        game = Game.objects.create(name="Multi Region", system=self.gba)
        rs_usa = ROMSet.objects.create(game=game, region="USA")
        f_usa = self.tmp_path / "usa.gba"
        f_usa.write_bytes(b"usa")
        ROM.objects.create(
            rom_set=rs_usa, file_path=str(f_usa), file_name="usa.gba", file_size=3
        )
        rs_jp = ROMSet.objects.create(game=game, region="Japan")
        f_jp = self.tmp_path / "jp.gba"
        f_jp.write_bytes(b"jp")
        ROM.objects.create(
            rom_set=rs_jp, file_path=str(f_jp), file_name="jp.gba", file_size=2
        )
        # Explicitly choose lower-scoring Japan ROMSet as default
        game.default_rom_set = rs_jp
        game.save(update_fields=["default_rom_set"])

        with patch("library.romset_scoring.get_best_romset") as mock_best:
            chosen = get_default_romset(game)
        assert chosen == rs_jp
        mock_best.assert_not_called()

        zip_path = self.tmp_path / "once.zip"
        with patch(
            "library.multidownload.get_default_romset",
            wraps=multidownload.get_default_romset,
        ) as spy:
            create_multi_game_bundle([game], zip_path)
        assert spy.call_count == 1

    def test_sweep_download_bundles_ignores_non_ascii_digit_filename(self):
        from library.multidownload import sweep_download_bundles

        weird = (
            self.bundle_dir / "\u00b2.zip"
        )  # superscript 2: isdigit() True, int() fails
        weird.write_bytes(b"not a job")

        deleted = sweep_download_bundles()
        assert deleted == 0
        assert weird.exists()


class TestBundleSurvivesUnsafeArchiveMember(TestCase):
    def test_unsafe_member_fails_only_its_game(self):
        from contextlib import contextmanager
        from unittest.mock import patch

        from library.archive import ZipSlipError
        from library.download import get_rom_file

        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = Path(tmpdir.name)
        system = System.objects.create(
            name="GBA Slip", slug="gba-slip", extensions=[".gba"], folder_names=[]
        )
        games = []
        for name in ("Bad", "Good"):
            game = Game.objects.create(name=name, system=system)
            rom_set = ROMSet.objects.create(game=game)
            path = tmp / f"{name}.gba"
            path.write_bytes(name.encode())
            ROM.objects.create(
                rom_set=rom_set, file_path=str(path), file_name=path.name, file_size=3
            )
            games.append(game)

        @contextmanager
        def unsafe_for_bad(rom, member=None, temp_dir=None):
            if rom.file_name == "Bad.gba":
                raise ZipSlipError("../escape.gba leaves the archive")
            with get_rom_file(rom, member, temp_dir) as result:
                yield result

        with patch("library.multidownload.get_rom_file", unsafe_for_bad):
            progress = create_multi_game_bundle(games, tmp / "bundle.zip")

        assert (progress.games_included, progress.games_failed) == (1, 1)
        with zipfile.ZipFile(tmp / "bundle.zip") as zf:
            assert "Good/Good.gba" in zf.namelist()


class TestExtractionFolders(TestCase):
    """Jobs extract archived ROMs into folders named after them, which the
    bundle sweep removes once their job no longer runs (a killed worker)."""

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmp_path = Path(tmpdir.name)
        self.bundle_dir = self.tmp_path / "bundles"
        self.enterContext(override_settings(DOWNLOAD_BUNDLE_DIR=str(self.bundle_dir)))

    def make_archived_game(self) -> Game:
        system = System.objects.create(
            name="GBA Zip", slug="gba-zip", extensions=[".gba"], folder_names=[]
        )
        game = Game.objects.create(name="Zipped", system=system)
        game.default_rom_set = ROMSet.objects.create(game=game)
        game.save()
        archive = self.tmp_path / "Zipped.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Zipped.gba", b"\x00zipped")
        ROM.objects.create(
            rom_set=game.default_rom_set,
            file_path=str(archive),
            file_name=archive.name,
            file_size=7,
            archive_path=str(archive),
            path_in_archive="Zipped.gba",
        )
        return game

    def test_bundle_extracts_into_the_folder_named_after_it(self):
        from unittest.mock import patch

        from library import download
        from library.multidownload import get_bundle_path

        zip_path = get_bundle_path(7)
        folders = []

        def recording(rom, member=None, temp_dir=None):
            folders.append(temp_dir)
            assert Path(temp_dir).is_dir()
            return download.get_rom_file(rom, member, temp_dir)

        with patch("library.multidownload.get_rom_file", recording):
            create_multi_game_bundle([self.make_archived_game()], zip_path)

        assert folders == [self.bundle_dir / "7"]
        assert not (self.bundle_dir / "7").exists()
        with zipfile.ZipFile(zip_path) as zf:
            assert zf.read("Zipped/Zipped.gba") == b"\x00zipped"

    def test_sweep_removes_folders_of_jobs_that_no_longer_run(self):
        from library.models import SendJob
        from library.multidownload import get_send_temp_dir, sweep_download_bundles

        def folder(name: str) -> Path:
            path = self.bundle_dir / name
            path.mkdir(parents=True)
            (path / "Zipped.gba").write_bytes(b"\x00partial")
            return path

        def download(status: str) -> Path:
            job = DownloadJob.objects.create(
                game_ids=[1], system_slug="gba", status=status
            )
            return folder(str(job.pk))

        def send(status: str) -> Path:
            job = SendJob.objects.create(status=status)
            path = get_send_temp_dir(job.pk)
            assert path.parent == self.bundle_dir
            return folder(path.name)

        kept = [
            download(DownloadJob.STATUS_PENDING),
            download(DownloadJob.STATUS_RUNNING),
            send(SendJob.STATUS_PENDING),
            send(SendJob.STATUS_TESTING),
            send(SendJob.STATUS_RUNNING),
        ]
        removed = [
            download(DownloadJob.STATUS_FAILED),
            download(DownloadJob.STATUS_COMPLETED),
            send(SendJob.STATUS_FAILED),
            send(SendJob.STATUS_COMPLETED),
            folder("99999"),  # its job was deleted
            folder("send-99999"),
        ]
        foreign = folder("not-a-job")

        assert sweep_download_bundles() == len(removed)

        assert all(path.exists() for path in kept)
        assert not any(path.exists() for path in removed)
        assert foreign.exists()
