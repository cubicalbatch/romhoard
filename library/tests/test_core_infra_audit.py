"""Regression tests for Stage 1A core infrastructure, models, cleanup, and admin."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import psycopg
import pytest
from django.apps import apps
from django.contrib import admin
from django.db import OperationalError, ProgrammingError, connection
from django.test import RequestFactory

from library.job_cleanup import ORPHAN_ERROR, mark_orphaned_jobs
from library.models import (
    DownloadJob,
    Game,
    Genre,
    HasheousCache,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    ROM,
    ROMSet,
    ScreenScraperLookupCache,
    SendJob,
    Setting,
    System,
    UploadJob,
)
from library.selection import estimate_games_size
from library.system_loader import get_systems_config, sync_systems

ROOT = Path(__file__).resolve().parents[2]


def _insert_procrastinate_job(
    heartbeat_age_seconds: int | None, status: str = "doing"
) -> str:
    with connection.cursor() as cursor:
        worker_id = None
        if heartbeat_age_seconds is not None:
            cursor.execute(
                "INSERT INTO procrastinate_workers (last_heartbeat) "
                "VALUES (now() - make_interval(secs => %s)) RETURNING id",
                [heartbeat_age_seconds],
            )
            worker_id = cursor.fetchone()[0]
        cursor.execute(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, worker_id) "
            "VALUES ('background', 'library.tasks.queue_metadata_batch', %s, %s) RETURNING id",
            [status, worker_id],
        )
        return str(cursor.fetchone()[0])


def _procrastinate_status(task_id: str) -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT status FROM procrastinate_jobs WHERE id = %s", [int(task_id)]
        )
        return cursor.fetchone()[0]


@pytest.mark.django_db
class TestModelsStage1A:
    def test_metadata_batch_fields_and_unmatched_count(self):
        system = System.objects.create(
            name="MB Sys", slug="mb-sys", extensions=[".rom"], folder_names=[]
        )
        games = [
            Game.objects.create(name=f"MB Game {i}", system=system) for i in range(4)
        ]
        batch = MetadataBatch.objects.create(
            system_slug="mb-sys",
            status=MetadataBatch.STATUS_QUEUING,
            task_id="batch-task-1",
            error="",
        )
        assert MetadataBatch.STATUS_FAILED == "failed"
        assert batch.task_id == "batch-task-1"
        MetadataJob.objects.create(
            batch=batch,
            game=games[0],
            status=MetadataJob.STATUS_COMPLETED,
            matched=True,
        )
        MetadataJob.objects.create(
            batch=batch,
            game=games[1],
            status=MetadataJob.STATUS_COMPLETED,
            matched=False,
        )
        MetadataJob.objects.create(
            batch=batch, game=games[2], status=MetadataJob.STATUS_FAILED
        )
        MetadataJob.objects.create(
            batch=batch,
            game=games[3],
            status=MetadataJob.STATUS_COMPLETED,
            matched=False,
        )
        assert batch.total_count == 4
        assert batch.matched_count == 1
        assert batch.failed_count == 1
        assert batch.unmatched_count == 2

    def test_download_job_supports_rom_set_fk(self):
        system = System.objects.create(
            name="DL Sys", slug="dl-sys", extensions=[".rom"], folder_names=[]
        )
        game = Game.objects.create(name="DL Game", system=system)
        rom_set = ROMSet.objects.create(game=game, region="USA", revision="Rev 1")
        job = DownloadJob.objects.create(
            game_ids=[game.pk], system_slug=system.slug, rom_set=rom_set
        )
        job.refresh_from_db()
        assert job.rom_set == rom_set
        assert list(rom_set.download_jobs.all()) == [job]

    def test_send_job_files_processed_includes_images(self):
        job = SendJob.objects.create(
            files_total=4,
            files_uploaded=1,
            files_skipped=1,
            files_failed=0,
            images_uploaded=1,
            images_skipped=1,
            images_failed=0,
            status=SendJob.STATUS_RUNNING,
        )
        assert job.files_processed == 4
        assert job.progress_percent == 100

    def test_upload_job_progress_percent_clamped_and_handles_archives(self):
        # Archive with 50 ROMs inside 1 uploaded file must clamp to 100%, not 5000%.
        archive_job = UploadJob.objects.create(
            status=UploadJob.STATUS_PROCESSING,
            files_total=1,
            games_added=50,
        )
        assert archive_job.progress_percent == 100

        # More unidentified archive members than uploaded archives must not go negative.
        unidentified_job = UploadJob.objects.create(
            status=UploadJob.STATUS_PROCESSING,
            files_total=1,
            games_added=1,
            unidentified_files=[
                {"filename": "a.bin"},
                {"filename": "b.bin"},
                {"filename": "c.bin"},
            ],
        )
        assert 0 <= unidentified_job.progress_percent <= 100

        # Zero files_total in uploading phase stays 0.
        empty_upload = UploadJob.objects.create(
            status=UploadJob.STATUS_UPLOADING,
            files_total=0,
            files_uploaded=2,
        )
        assert empty_upload.progress_percent == 0

    def test_romset_rom_count_and_is_multi_disc_use_prefetch_cache(
        self, django_assert_num_queries
    ):
        system = System.objects.create(
            name="PS1", slug="ps1-pref", extensions=[".chd"], folder_names=[]
        )
        game = Game.objects.create(name="FF7", system=system)
        rs_multi = ROMSet.objects.create(game=game, region="USA")
        ROM.objects.create(
            rom_set=rs_multi,
            file_path="/roms/ff7_1.chd",
            file_name="ff7_1.chd",
            file_size=100,
            disc=1,
        )
        ROM.objects.create(
            rom_set=rs_multi,
            file_path="/roms/ff7_2.chd",
            file_name="ff7_2.chd",
            file_size=100,
            disc=2,
        )
        rs_single = ROMSet.objects.create(game=game, region="Europe")
        ROM.objects.create(
            rom_set=rs_single,
            file_path="/roms/ff7_eu.chd",
            file_name="ff7_eu.chd",
            file_size=100,
        )

        prefetched = list(
            ROMSet.objects.filter(game=game).prefetch_related("roms").order_by("region")
        )
        with django_assert_num_queries(0):
            counts = [(rs.region, rs.rom_count, rs.is_multi_disc) for rs in prefetched]
        assert counts == [("Europe", 1, False), ("USA", 2, True)]

        # Unprefetched fallback still works.
        fresh = ROMSet.objects.get(pk=rs_multi.pk)
        assert fresh.rom_count == 2
        assert fresh.is_multi_disc is True

    def test_genre_save_deduplicates_colliding_slugs(self):
        g1 = Genre.objects.create(name="Action / Adventure")
        g2 = Genre.objects.create(name="Action-Adventure")
        g3 = Genre.objects.create(name="???")
        assert g1.slug == "action-adventure"
        assert g2.slug == "action-adventure-1"
        assert g3.slug == "genre"

        # Re-saving an existing Genre with cleared slug keeps its own slug.
        g1.slug = ""
        g1.save()
        assert g1.slug == "action-adventure"

    def test_indexes_added_and_redundant_cache_indexes_removed(self):
        rom_index_fields = [tuple(idx.fields) for idx in ROM._meta.indexes]
        assert ("file_path",) in rom_index_fields
        assert ("archive_path",) in rom_index_fields
        assert ("file_name", "file_size") in rom_index_fields

        meta_job_index_fields = [tuple(idx.fields) for idx in MetadataJob._meta.indexes]
        assert ("game", "status") in meta_job_index_fields

        assert HasheousCache._meta.indexes == []
        assert ScreenScraperLookupCache._meta.indexes == []


@pytest.mark.django_db
class TestJobCleanupStage1A:
    def test_orphan_cleanup_fails_stuck_queuing_metadata_batch(self):
        dead_id = _insert_procrastinate_job(heartbeat_age_seconds=600)
        live_id = _insert_procrastinate_job(heartbeat_age_seconds=5)
        dead_batch = MetadataBatch.objects.create(
            status=MetadataBatch.STATUS_QUEUING, task_id=dead_id
        )
        live_batch = MetadataBatch.objects.create(
            status=MetadataBatch.STATUS_QUEUING, task_id=live_id
        )

        cleaned = mark_orphaned_jobs()

        assert cleaned == 1
        dead_batch.refresh_from_db()
        live_batch.refresh_from_db()
        assert dead_batch.status == MetadataBatch.STATUS_FAILED
        assert dead_batch.error == ORPHAN_ERROR
        assert dead_batch.completed_at is not None
        assert live_batch.status == MetadataBatch.STATUS_QUEUING
        assert live_batch.completed_at is None

    def test_orphan_cleanup_fails_dead_doing_procrastinate_jobs(self):
        dead_id = _insert_procrastinate_job(heartbeat_age_seconds=600)
        pruned_id = _insert_procrastinate_job(heartbeat_age_seconds=None)
        live_id = _insert_procrastinate_job(heartbeat_age_seconds=5)

        mark_orphaned_jobs()

        assert _procrastinate_status(dead_id) == "failed"
        assert _procrastinate_status(pruned_id) == "failed"
        assert _procrastinate_status(live_id) == "doing"

    def test_orphan_cleanup_propagates_genuine_db_errors_and_skips_missing_tables(self):
        # Genuine operational DB error must propagate, not be swallowed as 0.
        with patch("library.job_cleanup.connection") as mock_conn:
            mock_conn.ops = connection.ops
            mock_conn.cursor.return_value.__enter__.return_value.execute.side_effect = (
                OperationalError("connection lost")
            )
            with pytest.raises(OperationalError, match="connection lost"):
                mark_orphaned_jobs()

        # ProgrammingError for something other than missing table must propagate.
        syntax_err = ProgrammingError("syntax error")
        syntax_err.__cause__ = psycopg.errors.SyntaxError("syntax error")
        with patch("library.job_cleanup.connection") as mock_conn:
            mock_conn.ops = connection.ops
            mock_conn.cursor.return_value.__enter__.return_value.execute.side_effect = (
                syntax_err
            )
            with pytest.raises(ProgrammingError, match="syntax error"):
                mark_orphaned_jobs()

        # Missing table (SQLSTATE 42P01) returns 0 cleanly.
        missing_err = ProgrammingError("relation does not exist")
        missing_err.__cause__ = psycopg.errors.UndefinedTable("relation does not exist")
        with patch("library.job_cleanup.connection") as mock_conn:
            mock_conn.ops = connection.ops
            mock_conn.cursor.return_value.__enter__.return_value.execute.side_effect = (
                missing_err
            )
            assert mark_orphaned_jobs() == 0


class TestSlugsAndSanitizeFilename:
    def test_sanitize_filename(self):
        from library.slugs import sanitize_filename

        assert sanitize_filename("Super Mario: World?") == "Super Mario_ World_"
        assert sanitize_filename('a<b>c:d"e/f\\g|h?i*j') == "a_b_c_d_e_f_g_h_i_j"
        assert sanitize_filename("bad\x00name\x1f\x7f.rom") == "bad_name__.rom"
        assert sanitize_filename("  ...Game.gba...  ") == "Game.gba"
        assert sanitize_filename("") == "_"
        assert sanitize_filename(".") == "_"
        assert sanitize_filename("..") == "_"
        assert sanitize_filename(" . . . ") == "_"
        assert sanitize_filename("..", fallback="unnamed") == "unnamed"


@pytest.mark.django_db
class TestSelectionCoercion:
    def test_estimate_games_size_handles_string_and_invalid_ids(self):
        system = System.objects.create(
            name="Sel Sys", slug="sel-sys", extensions=[".rom"], folder_names=[]
        )
        game = Game.objects.create(name="Sel Game", system=system)
        rs = ROMSet.objects.create(game=game)
        ROM.objects.create(
            rom_set=rs, file_path="/sel.rom", file_name="sel.rom", file_size=4096
        )
        game.default_rom_set = rs
        game.save(update_fields=["default_rom_set"])

        assert estimate_games_size([str(game.pk)]) == 4096
        assert estimate_games_size([str(game.pk), "bad", None, True, 3.14]) == 4096
        assert estimate_games_size(["not-an-int", None]) == 0
        assert estimate_games_size(None) == 0
        assert estimate_games_size("123") == 0


@pytest.mark.django_db
class TestSystemLoaderAndAppReady:
    def test_sync_systems_creates_updates_and_preserves_custom_systems(self):
        custom = System.objects.create(
            name="Custom", slug="custom-only", extensions=[".cst"], folder_names=[]
        )
        config = get_systems_config()
        first_slug = config[0]["slug"]
        System.objects.update_or_create(
            slug=first_slug,
            defaults={
                "name": "Outdated Name",
                "extensions": [],
                "folder_names": [],
            },
        )

        sync_systems()

        refreshed = System.objects.get(slug=first_slug)
        assert refreshed.name == config[0]["name"]
        assert System.objects.filter(pk=custom.pk).exists()
        assert System.objects.count() >= len(config) + 1

    def test_library_config_ready_does_no_db_queries_or_http_calls(
        self, django_assert_num_queries
    ):
        config = apps.get_app_config("library")
        with (
            patch.object(sys, "argv", ["manage.py", "runserver"]),
            patch(
                "library.metadata.screenscraper.validate_credentials"
            ) as mock_validate,
            django_assert_num_queries(0),
        ):
            config.ready()
        mock_validate.assert_not_called()


@pytest.mark.django_db
class TestAdminStage1A:
    def test_missing_models_are_registered_in_admin(self):
        assert UploadJob in admin.site._registry
        assert ImageMigrationJob in admin.site._registry
        assert ScreenScraperLookupCache in admin.site._registry

    def test_setting_admin_encrypts_sensitive_values_without_double_encrypting(self):
        model_admin = admin.site._registry[Setting]
        request = RequestFactory().post("/admin/library/setting/add/")
        obj = Setting(key="screenscraper_password", value="plain-secret")

        model_admin.save_model(request, obj, form=None, change=False)

        stored = Setting.objects.get(key="screenscraper_password")
        assert stored.value != "plain-secret"
        assert isinstance(stored.value, str) and stored.value.startswith("enc:")
        assert Setting.get("screenscraper_password") == "plain-secret"

        # Re-saving an already-encrypted value in admin must not double-encrypt it.
        model_admin.save_model(request, stored, form=None, change=True)
        assert Setting.get("screenscraper_password") == "plain-secret"


class TestSettingsStage1A:
    def test_django_logger_includes_file_handler_when_log_file_is_set(self, tmp_path):
        env = os.environ.copy()
        env["DJANGO_SECRET_KEY"] = "test-secret"
        env["LOG_FILE"] = str(tmp_path / "server.log")
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from romhoard.settings import LOGGING; "
                "print(','.join(LOGGING['loggers']['django']['handlers']))",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert set(result.stdout.strip().split(",")) == {"console", "file"}

    @pytest.mark.parametrize("secure_env,expected", [("", False), ("true", True)])
    def test_secure_cookies_env_toggle(self, secure_env, expected):
        env = os.environ.copy()
        env["DJANGO_SECRET_KEY"] = "test-secret"
        if secure_env:
            env["SECURE_COOKIES"] = secure_env
        else:
            env.pop("SECURE_COOKIES", None)
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import romhoard.settings as s; "
                "print(getattr(s, 'SESSION_COOKIE_SECURE', False), "
                "getattr(s, 'CSRF_COOKIE_SECURE', False))",
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"{expected} {expected}"
