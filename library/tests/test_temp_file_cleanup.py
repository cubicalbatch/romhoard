"""Download bundles and upload temp files are deleted once nothing needs them."""

import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.utils import timezone
from procrastinate.contrib.django import app
from procrastinate.exceptions import JobAborted

from library import tasks
from library.models import ROM, DownloadJob, Game, ROMSet, System, UploadJob
from library.queues import ALL_QUEUES
from romcollections.models import Collection, CoverJob

pytestmark = pytest.mark.django_db


class WorkerKilled(BaseException):
    """Stands in for SIGKILL: no `except Exception` cleanup runs."""


@pytest.fixture
def bundle_dir(tmp_path, settings) -> Path:
    settings.DOWNLOAD_BUNDLE_DIR = str(tmp_path / "bundles")
    return tmp_path / "bundles"


@pytest.fixture
def upload_dir(tmp_path, settings) -> Path:
    settings.UPLOAD_TEMP_DIR = str(tmp_path / "uploads")
    return tmp_path / "uploads"


@pytest.fixture
def system() -> System:
    return System.objects.create(
        slug="cleanup", name="Cleanup", extensions=[".rom"], folder_names=[]
    )


@pytest.fixture
def game(tmp_path, system) -> Game:
    """A game whose single ROM file exists on disk."""
    rom_path = tmp_path / "roms" / "Adventure.rom"
    rom_path.parent.mkdir()
    rom_path.write_bytes(b"rom contents")
    game = Game.objects.create(system=system, name="Adventure")
    rom_set = ROMSet.objects.create(game=game, source_path=str(rom_path.parent))
    game.default_rom_set = rom_set
    game.save()
    ROM.objects.create(
        rom_set=rom_set,
        file_path=str(rom_path),
        file_name=rom_path.name,
        file_size=rom_path.stat().st_size,
    )
    return game


def download_job(**fields) -> DownloadJob:
    fields.setdefault("game_ids", [1])
    return DownloadJob.objects.create(system_slug="cleanup", **fields)


def write_bundle(bundle_dir: Path, job_id: int) -> Path:
    bundle_dir.mkdir(exist_ok=True)
    path = bundle_dir / f"{job_id}.zip"
    path.write_bytes(b"PK partial bundle")
    return path


def upload_job_dir(upload_dir: Path, job: UploadJob, filename="game.rom") -> Path:
    folder = upload_dir / str(job.pk)
    folder.mkdir(parents=True)
    (folder / filename).write_bytes(b"\x00uploaded rom")
    return folder


def worker_context(aborted: bool = False) -> MagicMock:
    context = MagicMock()
    context.should_abort.return_value = aborted
    return context


def procrastinate_job_count() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM procrastinate_jobs")
        return cursor.fetchone()[0]


# --- Download bundles -------------------------------------------------------


def test_bundle_is_written_to_bundle_dir_under_job_id(bundle_dir, game):
    job = download_job(game_ids=[game.pk], task_id="t1")

    tasks.create_download_bundle.func(job.pk)

    job.refresh_from_db()
    assert job.status == DownloadJob.STATUS_COMPLETED
    assert job.file_path == str(bundle_dir / f"{job.pk}.zip")
    with zipfile.ZipFile(job.file_path) as bundle:
        assert bundle.read("Adventure/Adventure.rom") == b"rom contents"
    assert job.file_name.startswith("cleanup_") and job.file_name.endswith(".zip")


def test_bundle_of_killed_worker_is_found_and_deleted(bundle_dir, game):
    """A worker killed mid-write never records file_path; the sweep still finds it."""
    job = download_job(game_ids=[game.pk], task_id="t1")
    rom = ROM.objects.get()

    def killed_after_first_file(_game):
        yield rom.file_name, rom.file_path
        raise WorkerKilled

    with patch("library.multidownload.iter_game_files", killed_after_first_file):
        with pytest.raises(WorkerKilled):
            tasks.create_download_bundle.func(job.pk)

    job.refresh_from_db()
    partial = bundle_dir / f"{job.pk}.zip"
    assert job.status == DownloadJob.STATUS_RUNNING
    assert job.file_path == ""
    assert partial.exists()

    # The worker might still be alive: keep the file while the job runs.
    tasks.cleanup_download_bundles.func(0)
    assert partial.exists()

    # cleanup_orphaned_jobs fails the job once its worker is gone.
    DownloadJob.objects.filter(pk=job.pk).update(
        status=DownloadJob.STATUS_FAILED, completed_at=timezone.now()
    )
    tasks.cleanup_download_bundles.func(0)
    assert not partial.exists()
    # The failed record stays a while so the user can see why.
    assert DownloadJob.objects.filter(pk=job.pk).exists()


def test_sweep_deletes_expired_bundle_and_job(bundle_dir):
    job = download_job(
        status=DownloadJob.STATUS_COMPLETED,
        expires_at=timezone.now() - timedelta(minutes=1),
    )
    bundle = write_bundle(bundle_dir, job.pk)
    job.file_path = str(bundle)
    job.save()

    tasks.cleanup_download_bundles.func(0)

    assert not bundle.exists()
    assert not DownloadJob.objects.filter(pk=job.pk).exists()


def test_sweep_keeps_unexpired_bundle(bundle_dir):
    job = download_job(
        status=DownloadJob.STATUS_COMPLETED,
        expires_at=timezone.now() + timedelta(minutes=30),
    )
    bundle = write_bundle(bundle_dir, job.pk)
    job.file_path = str(bundle)
    job.save()

    tasks.cleanup_download_bundles.func(0)

    assert bundle.exists()
    assert DownloadJob.objects.filter(pk=job.pk).exists()


def test_sweep_deletes_old_failed_jobs_and_unowned_bundles(bundle_dir):
    old_failure = download_job(
        status=DownloadJob.STATUS_FAILED,
        completed_at=timezone.now() - timedelta(hours=2),
    )
    pending = download_job(status=DownloadJob.STATUS_PENDING)
    pending_bundle = write_bundle(bundle_dir, pending.pk)
    unowned = write_bundle(bundle_dir, pending.pk + 1000)
    unrelated = bundle_dir / "notes.txt"
    unrelated.write_text("not a bundle")

    tasks.cleanup_download_bundles.func(0)

    assert not DownloadJob.objects.filter(pk=old_failure.pk).exists()
    assert pending_bundle.exists()
    assert not unowned.exists()
    assert unrelated.exists()


# --- Upload temp dirs -------------------------------------------------------


def test_failed_upload_removes_temp_dir(upload_dir):
    job = UploadJob.objects.create(status=UploadJob.STATUS_PROCESSING)
    folder = upload_job_dir(upload_dir, job)

    with patch(
        "library.upload.detect_system_from_extension",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError):
            tasks.process_upload_job.func(worker_context(), job.pk)

    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_FAILED
    assert not folder.exists()


def test_cancelled_upload_removes_temp_dir(upload_dir):
    job = UploadJob.objects.create(status=UploadJob.STATUS_PROCESSING)
    folder = upload_job_dir(upload_dir, job)
    with pytest.raises(JobAborted):
        tasks.process_upload_job.func(worker_context(aborted=True), job.pk)

    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_CANCELLED
    assert not folder.exists()


def test_upload_awaiting_input_keeps_temp_files(upload_dir):
    job = UploadJob.objects.create(status=UploadJob.STATUS_PROCESSING)
    folder = upload_job_dir(upload_dir, job, filename="mystery.bin")

    with (
        patch("library.upload.detect_system_from_extension", return_value=None),
        patch("library.upload.identify_rom_by_hash", return_value=None),
    ):
        tasks.process_upload_job.func(worker_context(), job.pk)
    tasks.cleanup_upload_temp_dirs.func(0)

    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_AWAITING_INPUT
    assert job.unidentified_files == [
        {"temp_path": str(folder / "mystery.bin"), "filename": "mystery.bin"}
    ]
    assert (folder / "mystery.bin").exists()


def test_abandoned_upload_is_failed_and_its_files_removed(upload_dir):
    now = timezone.now()
    abandoned = UploadJob.objects.create(files_total=3, files_uploaded=1)
    UploadJob.objects.filter(pk=abandoned.pk).update(
        created_at=now - timedelta(days=3), updated_at=now - timedelta(hours=25)
    )
    abandoned_dir = upload_job_dir(upload_dir, abandoned)
    # Started long ago but a file arrived recently: still uploading.
    active = UploadJob.objects.create(files_total=3, files_uploaded=2)
    UploadJob.objects.filter(pk=active.pk).update(
        created_at=now - timedelta(days=3), updated_at=now - timedelta(hours=1)
    )
    active_dir = upload_job_dir(upload_dir, active)

    tasks.cleanup_upload_temp_dirs.func(0)

    abandoned.refresh_from_db()
    assert abandoned.status == UploadJob.STATUS_FAILED
    assert abandoned.completed_at is not None
    assert abandoned.errors and "abandoned" in abandoned.errors[0].lower()
    assert not abandoned_dir.exists()
    active.refresh_from_db()
    assert active.status == UploadJob.STATUS_UPLOADING
    assert active_dir.exists()


def test_sweep_removes_dirs_only_of_finished_or_deleted_uploads(upload_dir):
    def job_dir(status: str) -> Path:
        return upload_job_dir(upload_dir, UploadJob.objects.create(status=status))

    kept = [
        job_dir(UploadJob.STATUS_UPLOADING),
        job_dir(UploadJob.STATUS_PROCESSING),
        job_dir(UploadJob.STATUS_AWAITING_INPUT),
    ]
    removed = [
        job_dir(UploadJob.STATUS_COMPLETED),
        job_dir(UploadJob.STATUS_FAILED),  # e.g. failed by the orphan sweep
        job_dir(UploadJob.STATUS_CANCELLED),
    ]
    deleted_job = UploadJob.objects.create()
    removed.append(upload_job_dir(upload_dir, deleted_job))
    deleted_job.delete()
    foreign = upload_dir / "not-a-job"
    foreign.mkdir()

    tasks.cleanup_upload_temp_dirs.func(0)

    assert all(folder.exists() for folder in kept)
    assert not any(folder.exists() for folder in removed)
    assert foreign.exists()


@pytest.mark.parametrize("missing_member", [True, False])
def test_failed_extraction_leaves_no_temp_file(
    tmp_path, monkeypatch, upload_dir, system, missing_member
):
    """A ROM extracted from an uploaded archive never leaks its temp file."""
    import tempfile

    system_tmp = tmp_path / "system-tmp"
    system_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(system_tmp))
    job = UploadJob.objects.create(status=UploadJob.STATUS_PROCESSING)
    folder = upload_dir / str(job.pk)
    folder.mkdir(parents=True)
    archive = folder / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("game.rom", b"rom contents")

    member = "absent.rom" if missing_member else "game.rom"
    with patch(
        "library.upload.ensure_destination_dir", side_effect=OSError("disk full")
    ):
        result = tasks._process_extracted_rom(str(archive), member, system, "", job)

    assert result["success"] is False
    assert list(system_tmp.iterdir()) == []
    assert list(folder.iterdir()) == [archive]


# --- Scheduling -------------------------------------------------------------


@pytest.mark.parametrize(
    "task_name",
    [
        "library.tasks.cleanup_download_bundles",
        "library.tasks.cleanup_upload_temp_dirs",
        "romcollections.tasks.cleanup_old_cover_jobs",
    ],
)
def test_cleanups_are_periodic_on_a_queue_with_a_worker(task_name):
    import romcollections.tasks  # noqa: F401 - registers its periodic tasks

    periodic = app.periodic_registry.periodic_tasks.get((task_name, ""))
    assert periodic is not None, f"{task_name} is not periodic"
    assert periodic.task.queue in ALL_QUEUES


def test_worker_startup_defers_no_jobs():
    from library.management.commands.worker import Command as WorkerCommand

    with patch("library.management.commands.worker.call_command"):
        WorkerCommand().handle(concurrency=1, queues="", name="")

    assert procrastinate_job_count() == 0


def test_old_cover_jobs_are_deleted_without_rescheduling():
    from romcollections.tasks import cleanup_old_cover_jobs

    collection = Collection.objects.create(slug="c", name="C", creator="me")

    def cover_job(age: timedelta, status=CoverJob.STATUS_COMPLETED) -> CoverJob:
        job = CoverJob.objects.create(
            collection=collection,
            job_type=CoverJob.JOB_TYPE_GENERATE,
            status=status,
            task_id=f"cover-{age.days}-{status}",
        )
        CoverJob.objects.filter(pk=job.pk).update(created_at=timezone.now() - age)
        return job

    old = cover_job(timedelta(days=8))
    old_failed = cover_job(timedelta(days=8), CoverJob.STATUS_FAILED)
    recent = cover_job(timedelta(days=1))
    old_running = cover_job(timedelta(days=8), CoverJob.STATUS_RUNNING)

    cleanup_old_cover_jobs.func(0)

    remaining = set(CoverJob.objects.values_list("pk", flat=True))
    assert remaining == {recent.pk, old_running.pk}
    assert old.pk not in remaining and old_failed.pk not in remaining
    assert procrastinate_job_count() == 0
