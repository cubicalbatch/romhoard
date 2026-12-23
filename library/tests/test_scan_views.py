"""Tests for scan views."""

from unittest.mock import patch

from django.test import TestCase, Client
from django.urls import reverse

from library.models import ScanJob


class TestScanFormHasheousDefault(TestCase):
    """Test Hasheous checkbox default state based on ScreenScraper configuration."""

    def setUp(self):
        self.client = Client()
        self.url = reverse("library:scan")

    def test_hasheous_checked_when_screenscraper_not_configured(self):
        """Hasheous checkbox should be checked by default when ScreenScraper is not configured."""
        with patch("library.views.scan.screenscraper_available", return_value=False):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        # Check that the checkbox has 'checked' attribute
        content = response.content.decode()
        # Find the use_hasheous checkbox input and verify it has 'checked'
        self.assertIn('name="use_hasheous"', content)
        # The checkbox should have 'checked' when screenscraper is not available
        # Look for the pattern where 'checked' appears after the id="use_hasheous"
        checkbox_section = content[content.find('id="use_hasheous"') :]
        checkbox_section = checkbox_section[: checkbox_section.find(">") + 1]
        self.assertIn("checked", checkbox_section)

    def test_hasheous_unchecked_when_screenscraper_configured(self):
        """Hasheous checkbox should be unchecked by default when ScreenScraper is configured."""
        with patch("library.views.scan.screenscraper_available", return_value=True):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        # Find the use_hasheous checkbox input and verify it does NOT have 'checked'
        self.assertIn('name="use_hasheous"', content)
        # The checkbox should NOT have 'checked' when screenscraper is available
        # Look for the pattern where 'checked' would appear after the id="use_hasheous"
        checkbox_section = content[content.find('id="use_hasheous"') :]
        checkbox_section = checkbox_section[: checkbox_section.find(">") + 1]
        self.assertNotIn("checked", checkbox_section)

    def test_screenscraper_configured_passed_to_context(self):
        """The screenscraper_configured variable should be passed to template context."""
        with patch("library.views.scan.screenscraper_available", return_value=True):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("screenscraper_configured", response.context)
        self.assertTrue(response.context["screenscraper_configured"])

        with patch("library.views.scan.screenscraper_available", return_value=False):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertIn("screenscraper_configured", response.context)
        self.assertFalse(response.context["screenscraper_configured"])


class TestScanStatusPartial(TestCase):
    """The scan status partial summarizes finished scans."""

    def test_completed_scan_shows_deleted_rom_count(self):
        """A completed scan lists how many stored ROMs it deleted."""
        ScanJob.objects.create(
            path="/roms",
            task_id="1",
            status=ScanJob.STATUS_COMPLETED,
            deleted_roms=4321,
        )

        response = self.client.get(reverse("library:scan_status"))

        content = response.content.decode()
        self.assertIn(">4321</div>", content)
        self.assertIn(">Deleted</div>", content)
        self.assertNotIn("Missing", content)


# --- Starting, rescanning, cancelling and configuring scans ---------------

import pytest  # noqa: E402

from library.models import Game, ROM, ROMSet, ScanPath, System  # noqa: E402

pytestmark = pytest.mark.django_db


@pytest.fixture
def no_tasks():
    """Publish scan tasks nowhere; give each a fresh ID."""
    with patch("library.tasks.run_scan") as task:
        task.configure.return_value.defer.side_effect = iter(range(1000, 2000))
        yield task


def start_scan(client, path, **options):
    return client.post(reverse("library:scan"), {"path": str(path), **options})


class TestNoSecondScanOfABusyPath:
    @pytest.mark.parametrize("status", [ScanJob.STATUS_PENDING, ScanJob.STATUS_RUNNING])
    def test_scan_form(self, client, tmp_path, no_tasks, status):
        ScanJob.objects.create(path=str(tmp_path), task_id="1", status=status)

        response = start_scan(client, tmp_path)

        assert response.status_code == 200
        assert "already" in response.context["error"]
        assert ScanJob.objects.count() == 1

    @pytest.mark.parametrize("status", [ScanJob.STATUS_PENDING, ScanJob.STATUS_RUNNING])
    def test_rescan(self, client, no_tasks, status):
        scan_path = ScanPath.objects.create(path="/roms")
        ScanJob.objects.create(path="/roms", task_id="1", status=status)

        response = client.post(reverse("library:rescan_path", args=[scan_path.pk]))

        assert response.status_code == 302
        assert ScanJob.objects.count() == 1

    def test_finished_scan_does_not_block(self, client, tmp_path, no_tasks):
        ScanJob.objects.create(
            path=str(tmp_path), task_id="1", status=ScanJob.STATUS_COMPLETED
        )

        assert start_scan(client, tmp_path).status_code == 302
        assert ScanJob.objects.filter(status=ScanJob.STATUS_PENDING).count() == 1

    def test_rescan_uses_saved_options(self, client, no_tasks):
        scan_path = ScanPath.objects.create(
            path="/roms", use_hasheous=False, fetch_metadata=False
        )

        client.post(reverse("library:rescan_path", args=[scan_path.pk]))

        job = ScanJob.objects.get()
        assert (job.path, job.use_hasheous, job.fetch_metadata) == (
            "/roms",
            False,
            False,
        )
        assert job.task_id == "1000"

    @pytest.mark.parametrize("how", ["form", "rescan"])
    def test_failed_enqueue_leaves_no_job(self, client, tmp_path, how):
        scan_path = ScanPath.objects.create(path=str(tmp_path))
        with (
            patch("library.tasks.enqueue_job", side_effect=RuntimeError("down")),
            pytest.raises(RuntimeError),
        ):
            if how == "form":
                start_scan(client, tmp_path)
            else:
                client.post(reverse("library:rescan_path", args=[scan_path.pk]))

        assert not ScanJob.objects.exists()


class TestScheduleInterval:
    def test_scan_form_rejects_unknown_interval(self, client, tmp_path, no_tasks):
        response = start_scan(
            client, tmp_path, schedule_enabled="on", schedule_interval="yearly"
        )

        assert response.status_code == 200
        assert response.context["error"] == "Choose a valid schedule interval."
        assert not ScanPath.objects.exists()
        assert not ScanJob.objects.exists()

    def test_scan_form_saves_schedule(self, client, tmp_path, no_tasks):
        start_scan(client, tmp_path, schedule_enabled="on", schedule_interval="weekly")

        scan_path = ScanPath.objects.get()
        assert scan_path.schedule_enabled
        assert scan_path.schedule_interval == ScanPath.SCHEDULE_WEEKLY

    def test_update_rejects_unknown_interval(self, client):
        scan_path = ScanPath.objects.create(path="/roms")
        url = reverse("library:update_scan_schedule", args=[scan_path.pk])

        response = client.post(
            url, {"schedule_enabled": "on", "schedule_interval": "yearly"}
        )

        assert response.status_code == 200
        scan_path.refresh_from_db()
        assert not scan_path.schedule_enabled
        assert scan_path.schedule_interval == ScanPath.SCHEDULE_DAILY

    def test_update_saves_schedule(self, client):
        scan_path = ScanPath.objects.create(path="/roms")
        url = reverse("library:update_scan_schedule", args=[scan_path.pk])

        client.post(url, {"schedule_enabled": "on", "schedule_interval": "hourly"})

        scan_path.refresh_from_db()
        assert scan_path.schedule_enabled
        assert scan_path.schedule_interval == ScanPath.SCHEDULE_HOURLY


def test_cancel_keeps_scan_that_just_started_running(client):
    """A scan read as pending may start before the abort reaches it.

    Its worker records CANCELLED when it stops; until then it still runs.
    """
    job = ScanJob.objects.create(
        path="/roms", task_id="123", status=ScanJob.STATUS_PENDING
    )

    def start_then_abort(task_id, abort):
        ScanJob.objects.filter(pk=job.pk).update(status=ScanJob.STATUS_RUNNING)
        return True  # Abort requested from the running task

    with patch(
        "library.views.scan.procrastinate_app.job_manager.cancel_job_by_id",
        side_effect=start_then_abort,
    ):
        client.post(reverse("library:cancel_scan_job", args=[job.pk]))

    job.refresh_from_db()
    assert job.status == ScanJob.STATUS_RUNNING


@pytest.mark.parametrize(
    "url_name",
    [
        "rescan_path",
        "delete_scan_path",
        "toggle_hasheous_path",
        "toggle_fetch_metadata_path",
        "update_scan_schedule",
        "clear_library",
    ],
)
def test_changes_require_post(client, url_name):
    """A prefetched or crawled link must never change the library."""
    scan_path = ScanPath.objects.create(path="/roms", use_hasheous=True)
    system = System.objects.create(
        name="Scan View", slug="scan-view", extensions=[], folder_names=[]
    )
    game = Game.objects.create(name="Kept", system=system)
    ROM.objects.create(
        rom_set=ROMSet.objects.create(game=game),
        file_path="/roms/kept.bin",
        file_name="kept.bin",
        file_size=1,
    )
    args = [] if url_name == "clear_library" else [scan_path.pk]

    response = client.get(reverse(f"library:{url_name}", args=args))

    assert response.status_code == 405
    assert ScanPath.objects.get().use_hasheous
    assert Game.objects.exists() and ROM.objects.exists()
    assert not ScanJob.objects.exists()


@pytest.mark.parametrize(
    "url_name", ["toggle_hasheous_path", "toggle_fetch_metadata_path"]
)
def test_toggles_flip_the_setting(client, url_name):
    scan_path = ScanPath.objects.create(path="/roms")
    field = "use_hasheous" if url_name == "toggle_hasheous_path" else "fetch_metadata"

    response = client.post(reverse(f"library:{url_name}", args=[scan_path.pk]))

    assert response.status_code == 200
    scan_path.refresh_from_db()
    assert getattr(scan_path, field) is False


def test_clear_library_deletes_everything(client):
    system = System.objects.create(
        name="Scan View", slug="scan-view", extensions=[], folder_names=[]
    )
    game = Game.objects.create(name="Gone", system=system)
    ROM.objects.create(
        rom_set=ROMSet.objects.create(game=game),
        file_path="/roms/gone.bin",
        file_name="gone.bin",
        file_size=1,
    )

    response = client.post(reverse("library:clear_library"))

    assert response["HX-Redirect"] == reverse("library:system_list")
    assert not Game.objects.exists() and not ROM.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("second_caller", ["rescan", "scheduler"])
def test_concurrent_callers_queue_one_scan_of_a_path(tmp_path, second_caller):
    """A double click, or a click racing the scheduler, queues one scan.

    Both callers wait right before inserting their job. Without a lock both
    have passed the "scan already active?" check by then.
    """
    import threading

    from django.db import connection

    from library import tasks

    scan_path = ScanPath.objects.create(path=str(tmp_path), schedule_enabled=True)
    barrier = threading.Barrier(2, timeout=1)
    real_create = ScanJob.objects.create

    def create_after_both_checked(**kwargs):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass  # The other caller is blocked before its check
        return real_create(**kwargs)

    def rescan():
        response = Client().post(reverse("library:rescan_path", args=[scan_path.pk]))
        assert response.status_code == 302

    callers = {"rescan": rescan, "scheduler": lambda: tasks.check_scheduled_scans(0)}
    errors = []

    def run(caller):
        try:
            caller()
        except BaseException as e:  # Surface assertion errors of the thread
            errors.append(e)
        finally:
            connection.close()

    with (
        patch.object(tasks, "enqueue_job"),
        patch.object(ScanJob.objects, "create", side_effect=create_after_both_checked),
    ):
        threads = [
            threading.Thread(target=run, args=(callers[name],))
            for name in ("rescan", second_caller)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert errors == []
    assert ScanJob.objects.filter(path=str(tmp_path)).count() == 1


def test_clear_library_deletes_image_files_romhoard_made(
    client, tmp_path, django_capture_on_commit_callbacks
):
    """Downloaded and uploaded artwork goes with its game; scanned art stays."""
    from library.models import GameImage

    system = System.objects.create(
        name="Scan View", slug="scan-view", extensions=[], folder_names=[]
    )
    game = Game.objects.create(name="Gone", system=system)
    files = {}
    for source in ("downloaded", "uploaded", "scanned"):
        files[source] = tmp_path / f"{source}.png"
        files[source].write_bytes(b"png")
        GameImage.objects.create(
            game=game, file_path=str(files[source]), file_name="x.png", source=source
        )

    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("library:clear_library"))

    assert not GameImage.objects.exists()
    assert not files["downloaded"].exists()
    assert not files["uploaded"].exists()
    assert files["scanned"].exists()
