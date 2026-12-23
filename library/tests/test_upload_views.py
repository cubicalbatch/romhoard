"""Regressions for upload retries, invalid requests, and file preservation."""

import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from library.models import ROM, Setting, System, UploadJob
from library.scanner import scan_directory
from library.system_loader import sync_systems
from library.tasks import queue_system_icon_fetch
from library.upload import sweep_upload_temp_dirs


pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "count,size",
    [
        ("bad", "1"),
        ("1", "bad"),
        ("-1", "1"),
        ("1", "-1"),
        (str(2**31), "1"),
        ("1", str(2**63)),
    ],
)
def test_invalid_upload_counts_do_not_create_jobs(client, count, size):
    with patch("library.upload.get_library_root", return_value="/library"):
        response = client.post(
            "/upload/start/", {"file_count": count, "total_size": size}
        )
    assert response.status_code == 400
    assert not UploadJob.objects.exists()


@pytest.mark.parametrize(
    "files",
    [
        [None],
        [1],
        [{"name": "game.rom", "size": "bad"}],
        [{"name": {}, "size": 1}],
        [{"name": "game.rom", "size": -1}],
    ],
)
def test_invalid_duplicate_checks_return_bad_request(client, files):
    response = client.post(
        "/upload/check-duplicates/", files, content_type="application/json"
    )
    assert response.status_code == 400


def test_upload_retry_preserves_first_file(client, tmp_path, settings):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    job = UploadJob.objects.create(files_total=2)
    url = f"/upload/{job.pk}/file/"
    first = client.post(url, {"file": SimpleUploadedFile("game.rom", b"original")})
    retry = client.post(url, {"file": SimpleUploadedFile("game.rom", b"replacement")})
    assert first.status_code == 200
    assert retry.status_code == 409
    assert (tmp_path / str(job.pk) / "game.rom").read_bytes() == b"original"
    job.refresh_from_db()
    assert job.files_uploaded == 1
    assert job.bytes_uploaded == len(b"original")


def test_processing_job_rejects_new_files(client, tmp_path, settings):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    job = UploadJob.objects.create(status=UploadJob.STATUS_PROCESSING)
    response = client.post(
        f"/upload/{job.pk}/file/", {"file": SimpleUploadedFile("game.rom", b"data")}
    )
    assert response.status_code == 400
    assert not list(tmp_path.iterdir())


def test_finalize_retry_only_enqueues_once_and_preserves_completed_job(client):
    job = UploadJob.objects.create(files_total=2, files_uploaded=1)
    with patch("library.tasks.process_upload_job.configure") as configure:
        configure.return_value.defer.return_value = 123
        first = client.post(f"/upload/{job.pk}/finalize/")
        retry = client.post(f"/upload/{job.pk}/finalize/")
        UploadJob.objects.filter(pk=job.pk).update(
            status=UploadJob.STATUS_COMPLETED, games_added=1
        )
        completed = client.post(f"/upload/{job.pk}/finalize/")
    assert first.json()["status"] == retry.json()["status"] == "processing"
    assert completed.json()["status"] == "completed"
    configure.return_value.defer.assert_called_once()
    job.refresh_from_db()
    assert job.games_added == 1


@pytest.mark.parametrize(
    "payload",
    [
        "invalid",
        "[]",
        '{"assignments": null}',
        '{"assignments": {}}',
        '{"assignments": {"unknown": "skip"}}',
    ],
)
def test_invalid_resolution_keeps_files_and_job_available(client, tmp_path, payload):
    rom = tmp_path / "unidentified.bin"
    rom.write_bytes(b"rom data")
    job = UploadJob.objects.create(
        status=UploadJob.STATUS_AWAITING_INPUT,
        unidentified_files=[{"temp_path": str(rom), "filename": rom.name}],
    )
    response = client.post(
        f"/upload/{job.pk}/resolve/", payload, content_type="application/json"
    )
    assert response.status_code == 400
    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_AWAITING_INPUT
    assert job.unidentified_files
    assert rom.read_bytes() == b"rom data"


def test_unknown_system_keeps_upload_available(client, tmp_path):
    rom = tmp_path / "unidentified.bin"
    rom.write_bytes(b"rom data")
    job = UploadJob.objects.create(
        status=UploadJob.STATUS_AWAITING_INPUT,
        unidentified_files=[{"temp_path": str(rom), "filename": rom.name}],
    )
    response = client.post(
        f"/upload/{job.pk}/resolve/",
        {"assignments": {str(rom): "unknown-system"}},
        content_type="application/json",
    )
    assert response.status_code == 400
    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_AWAITING_INPUT
    assert rom.exists()


def test_explicit_skip_completes_resolution(client, tmp_path, settings):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    job = UploadJob.objects.create(status=UploadJob.STATUS_AWAITING_INPUT)
    folder = tmp_path / str(job.pk)
    folder.mkdir()
    rom = folder / "unidentified.bin"
    rom.write_bytes(b"rom data")
    job.unidentified_files = [{"temp_path": str(rom), "filename": rom.name}]
    job.save()
    response = client.post(
        f"/upload/{job.pk}/resolve/",
        {"assignments": {str(rom): "skip"}},
        content_type="application/json",
    )
    assert response.status_code == 200
    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_COMPLETED
    assert job.games_skipped == 1
    assert not folder.exists()


@pytest.mark.parametrize(
    "slug,filename",
    [
        ("atarist", "Game (Europe).dim"),
        ("neocd", "Game (Japan).iso"),
        ("pcecd", "Game (Japan).chd"),
        ("cbm2", "Game.d64"),  # .d64 is otherwise C64's exclusive extension
        ("megaduck", "Game.bin"),
        ("channelf", "Game.bin"),
    ],
)
def test_resolved_upload_survives_library_rescan(
    client, tmp_path, settings, slug, filename
):
    """Uploads stored under <library_root>/<slug>/ keep their system on rescan."""
    sync_systems()
    settings.UPLOAD_TEMP_DIR = str(tmp_path / "uploads")
    library_root = tmp_path / "library"
    job = UploadJob.objects.create(
        status=UploadJob.STATUS_AWAITING_INPUT, fetch_metadata=False
    )
    upload = tmp_path / "uploads" / str(job.pk) / filename
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"\x00rom data")
    job.unidentified_files = [{"temp_path": str(upload), "filename": filename}]
    job.save()

    with (
        patch("library.upload.get_library_root", return_value=str(library_root)),
        patch("library.tasks.queue_game_followup"),
    ):
        response = client.post(
            f"/upload/{job.pk}/resolve/",
            {"assignments": {str(upload): slug}},
            content_type="application/json",
        )
    assert response.status_code == 200
    assert ROM.objects.get().file_path == str(library_root / slug / filename)

    result = scan_directory(str(library_root), fetch_metadata=False)

    assert (result["deleted_roms"], result["reclassified"]) == (0, 0)
    assert ROM.objects.get().rom_set.game.system.slug == slug


class TestUploadPageSettings:
    """The upload page has its own Library Root form."""

    def save(self, client, library_root: str) -> list[str]:
        """Post the form and return the flashed messages."""
        url = reverse("library:upload")
        response = client.post(
            url, {"save_library_settings": "1", "library_root": library_root}
        )
        assert (response.status_code, response["Location"]) == (302, url)
        return [str(message) for message in get_messages(response.wsgi_request)]

    def test_saves_library_root(self, client):
        assert self.save(client, " /roms ") == ["Library settings saved."]
        assert Setting.get("library_root") == "/roms"

    def test_rejects_relative_path(self, client):
        """Uploads would land wherever the server process happens to run."""
        Setting.set("library_root", "/roms")

        assert self.save(client, "my/roms") == [
            "Library Root Path must be an absolute path."
        ]
        assert Setting.get("library_root") == "/roms"


class TestResolveUnidentified:
    """The user's system choices are imported, and the job always ends."""

    @pytest.fixture(autouse=True)
    def directories(self, tmp_path, settings):
        settings.UPLOAD_TEMP_DIR = str(tmp_path / "uploads")
        Setting.set("library_root", str(tmp_path / "library"))

    @pytest.fixture
    def gba(self) -> System:
        sync_systems()
        return System.objects.get(slug="gba")

    def make_job(self, tmp_path, files: dict[str, bytes]) -> UploadJob:
        """Create a job awaiting a system for each uploaded file."""
        job = UploadJob.objects.create(
            status=UploadJob.STATUS_AWAITING_INPUT,
            files_total=len(files),
            fetch_metadata=False,
            task_id="1",
        )
        folder = tmp_path / "uploads" / str(job.pk)
        folder.mkdir(parents=True)
        for name, content in files.items():
            (folder / name).write_bytes(content)
            job.unidentified_files.append(
                {"temp_path": str(folder / name), "filename": name}
            )
        job.save()
        return job

    def resolve(self, client, job: UploadJob, *choices: str):
        """Assign `choices`, in order, to the job's files."""
        paths = [item["temp_path"] for item in job.unidentified_files]
        return client.post(
            reverse("library:resolve_unidentified", args=[job.pk]),
            {"assignments": dict(zip(paths, choices, strict=True))},
            content_type="application/json",
        )

    def test_blank_choice_is_rejected(self, client, tmp_path):
        """A file the user left alone is never dropped silently."""
        job = self.make_job(tmp_path, {"game.bin": b"rom"})

        response = self.resolve(client, job, "")

        assert response.status_code == 400
        assert response.json() == {"error": "Select a system or skip for every file"}
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_AWAITING_INPUT

    def test_results_are_counted(self, client, tmp_path, gba):
        """Counters and errors add up over the files; one failure stops none.

        A partly failed archive still counts the ROMs it imported, and keeps
        its warning next to its error.
        """
        job = self.make_job(
            tmp_path, {"a.gba": b"a", "b.gba": b"b", "c.gba": b"c", "d.gba": b"d"}
        )
        results = {
            "a.gba": {"success": True, "added": 2, "skipped": 1},
            "b.gba": {
                "success": False,
                "error": "broken",
                "added": 1,
                "warning": "bios.bin: skipped",
            },
            "c.gba": {"success": True, "added": 1, "skipped": 0},
        }

        with (
            patch(
                "library.upload.import_resolved_upload_file",
                create=True,
                side_effect=lambda job, path, name, system: results[name],
            ),
            patch("library.tasks.queue_system_icon_fetch") as queue_icons,
        ):
            response = self.resolve(client, job, "gba", "gba", "gba", "skip")

        assert response.status_code == 200
        assert response.json()["status"] == "completed"
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_COMPLETED
        assert (job.games_added, job.games_skipped, job.games_failed) == (4, 2, 1)
        assert job.errors == ["b.gba: broken", "b.gba: bios.bin: skipped"]
        assert job.unidentified_files == []
        queue_icons.assert_called_once_with()

    def test_sweep_spares_a_resolution_after_a_long_wait(self, client, tmp_path, gba):
        """A user answering a day later is importing, not interrupted.

        Claiming the job and saving each file's progress both mark it alive,
        so the sweep of silent inline imports (24 hours) leaves it and its
        temp files alone, also after one file took longer than that.
        """
        job = self.make_job(tmp_path, {"a.gba": b"a", "b.gba": b"b"})
        a_day_ago = timezone.now() - timedelta(hours=25)
        UploadJob.objects.filter(pk=job.pk).update(updated_at=a_day_ago)
        seen = []

        def import_file(job, temp_path, filename, system):
            sweep_upload_temp_dirs()
            status = UploadJob.objects.get(pk=job.pk).status
            seen.append((status, Path(temp_path).exists()))
            # This file took over a day to import
            UploadJob.objects.filter(pk=job.pk).update(updated_at=a_day_ago)
            return {"success": True, "added": 1}

        with (
            patch(
                "library.upload.import_resolved_upload_file", side_effect=import_file
            ),
            patch("library.tasks.queue_system_icon_fetch"),
        ):
            response = self.resolve(client, job, "gba", "gba")

        assert response.status_code == 200, response.content
        assert seen == [(UploadJob.STATUS_PROCESSING, True)] * 2
        job.refresh_from_db()
        assert (job.status, job.errors, job.games_added) == (
            UploadJob.STATUS_COMPLETED,
            [],
            2,
        )

    def test_icon_fetch_already_queued(self, client, tmp_path, gba):
        """A waiting icon fetch covers the new system; the import still succeeds."""
        queue_system_icon_fetch()
        job = self.make_job(tmp_path, {"a.gba": b"a"})

        with patch(
            "library.upload.import_resolved_upload_file",
            return_value={"success": True, "added": 1},
        ):
            response = self.resolve(client, job, "gba")

        assert response.status_code == 200, response.content
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM procrastinate_jobs WHERE task_name = %s",
                ["library.tasks.auto_fetch_system_icons"],
            )
            assert cursor.fetchone() == (1,)

    def test_fatal_error_fails_the_job(self, client, tmp_path, gba):
        """The job must end itself: the sweep would only fail it 24 hours later."""
        job = self.make_job(tmp_path, {"a.gba": b"a"})

        with patch(
            "library.upload.import_resolved_upload_file",
            create=True,
            side_effect=RuntimeError("database gone"),
        ):
            response = self.resolve(client, job, "gba")

        assert response.status_code == 500
        assert "database gone" in response.json()["error"]
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_FAILED
        assert job.completed_at is not None
        assert any("database gone" in error for error in job.errors)
        assert not (tmp_path / "uploads" / str(job.pk)).exists()

    def test_interrupted_request_fails_the_job(self, client, tmp_path, gba):
        """The web server stopping mid-import is not an Exception."""
        job = self.make_job(tmp_path, {"a.gba": b"a"})

        with (
            patch(
                "library.upload.import_resolved_upload_file",
                create=True,
                side_effect=SystemExit(1),
            ),
            pytest.raises(SystemExit),
        ):
            self.resolve(client, job, "gba")

        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_FAILED

    def test_imports_loose_file_and_archive(self, client, tmp_path, gba):
        """With the real importer: an archive's ROM is stored as archived."""
        archive = tmp_path / "packed.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Packed Game (USA).gba", b"\x00packed")
        job = self.make_job(
            tmp_path,
            {
                "Loose Game (USA).gba": b"\x00loose",
                "Packed Game (USA).zip": archive.read_bytes(),
            },
        )

        with patch("library.tasks.queue_game_followup"):
            response = self.resolve(client, job, "gba", "gba")

        assert response.status_code == 200, response.content
        job.refresh_from_db()
        assert (job.status, job.errors) == (UploadJob.STATUS_COMPLETED, [])
        assert job.games_added == 2
        roms = {rom.rom_set.game.name: rom for rom in ROM.objects.all()}
        assert set(roms) == {"Loose Game", "Packed Game"}
        for rom in roms.values():
            assert rom.rom_set.game.system == gba
            assert rom.rom_set.game.default_rom_set == rom.rom_set
            stored = Path(rom.archive_path or rom.file_path)
            assert stored.parent == tmp_path / "library" / "gba"
            assert stored.exists()
        assert roms["Packed Game"].is_archived
        assert not (tmp_path / "uploads" / str(job.pk)).exists()

    def test_lists_the_bios_a_split_archive_leaves_out(self, client, tmp_path):
        """A skipped BIOS member is named in the job's messages, not dropped."""
        sync_systems()
        archive = tmp_path / "pack.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Alpha (USA).bin", b"\x00a")
            zf.writestr("Beta (USA).bin", b"\x00b")
            zf.writestr("md_bios.bin", b"\x00tmss")
        job = self.make_job(tmp_path, {"Pack.zip": archive.read_bytes()})

        with patch("library.tasks.queue_game_followup"):
            response = self.resolve(client, job, "genesis")

        assert response.status_code == 200, response.content
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_COMPLETED
        assert (job.games_added, job.games_skipped, job.games_failed) == (2, 1, 0)
        assert job.errors == ["Pack.zip: md_bios.bin: BIOS files are not imported"]


class TestCancelUpload:
    """Cancelling in the browser ends the job on the server at once."""

    def cancel(self, job: UploadJob, method: str = "post"):
        # Called directly: the route is library/urls.py's (another owner)
        from django.test import RequestFactory

        from library.views.upload import cancel_upload

        request = getattr(RequestFactory(), method)(f"/upload/{job.pk}/cancel/")
        return cancel_upload(request, job.pk)

    def test_uploading_job_is_cancelled_and_its_files_removed(
        self, client, tmp_path, settings
    ):
        settings.UPLOAD_TEMP_DIR = str(tmp_path)
        job = UploadJob.objects.create(files_total=2)
        url = f"/upload/{job.pk}/file/"
        client.post(url, {"file": SimpleUploadedFile("first.rom", b"first")})
        assert (tmp_path / str(job.pk) / "first.rom").exists()

        response = self.cancel(job)

        assert response.status_code == 200
        assert response.content == b'{"status": "cancelled"}'
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_CANCELLED
        assert job.completed_at is not None
        assert not (tmp_path / str(job.pk)).exists()
        # A file still on its way is refused and written nowhere
        late = client.post(url, {"file": SimpleUploadedFile("late.rom", b"late")})
        assert late.status_code == 400
        assert not (tmp_path / str(job.pk)).exists()

    def test_job_past_uploading_is_left_alone(self, tmp_path, settings):
        settings.UPLOAD_TEMP_DIR = str(tmp_path)
        job = UploadJob.objects.create(status=UploadJob.STATUS_PROCESSING)
        folder = tmp_path / str(job.pk)
        folder.mkdir()

        response = self.cancel(job)

        assert response.content == b'{"status": "processing"}'
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_PROCESSING
        assert folder.exists()

    def test_requires_post(self):
        job = UploadJob.objects.create()

        assert self.cancel(job, method="get").status_code == 405
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_UPLOADING
