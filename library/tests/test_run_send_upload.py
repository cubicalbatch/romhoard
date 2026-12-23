"""run_send_upload: extraction folder and stored progress of a send job."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from devices.models import Device
from library.models import SendJob
from library.multidownload import get_send_temp_dir
from library.tasks import run_send_upload
from library.tests.test_bundle_references import scan_whole_archive_game

pytestmark = pytest.mark.django_db


@pytest.fixture
def device() -> Device:
    return Device.objects.create(
        name="Handheld",
        slug="handheld",
        transfer_type=Device.TRANSFER_FTP,
        transfer_host="192.168.1.50",
        include_images=False,
    )


def run_send(job: SendJob, upload) -> None:
    """Run the send task against a fake FTP client calling `upload` per file."""
    client = MagicMock()
    client.connect.return_value = (True, "")
    client.test_write.return_value = (True, "")
    client.get_remote_size.return_value = None
    client.is_connected.return_value = True
    client.upload_file.side_effect = upload
    context = MagicMock()
    context.should_abort.return_value = False
    with patch("library.send.create_transfer_client", return_value=client):
        run_send_upload.func(context, job.pk)


def test_send_job_extracts_into_its_own_swept_folder(tmp_path, settings, device):
    """Archived files are extracted into `send-<job id>/`, which the bundle
    sweep finds after a killed worker, and the folder is gone afterwards."""
    settings.DOWNLOAD_BUNDLE_DIR = str(tmp_path / "bundles")
    game, expected = scan_whole_archive_game(tmp_path, "disc")
    job = SendJob.objects.create(device=device, game_ids=[game.pk], files_total=1)
    folders = set()

    def upload(local_path, remote_path, callback):
        folders.add(Path(local_path).parent)
        return True, ""

    run_send(job, upload)

    job.refresh_from_db()
    assert job.status == SendJob.STATUS_COMPLETED, job.error
    assert job.files_uploaded == len(expected)
    assert folders == {get_send_temp_dir(job.pk)}
    assert not get_send_temp_dir(job.pk).exists()


def test_stored_total_counts_every_part_of_a_multi_file_game(
    tmp_path, settings, device
):
    """The view counts one file per ROM; a disc archive sends three. Progress
    must never read "3 of 1 files" (or pass 100%) while they go out."""
    settings.DOWNLOAD_BUNDLE_DIR = str(tmp_path / "bundles")
    game, expected = scan_whole_archive_game(tmp_path, "disc")
    job = SendJob.objects.create(device=device, game_ids=[game.pk], files_total=1)
    seen = []

    def upload(local_path, remote_path, callback):
        stored = SendJob.objects.get(pk=job.pk)
        seen.append((stored.files_processed, stored.files_total))
        return True, ""

    run_send(job, upload)

    job.refresh_from_db()
    assert job.status == SendJob.STATUS_COMPLETED, job.error
    assert (job.files_uploaded, job.files_total) == (len(expected), len(expected))
    assert job.progress_percent == 100
    # Before the first file the view's estimate stands; once the send has
    # reported progress, the stored total is the real number of parts.
    assert [processed for processed, _ in seen] == [0, 1, 2]
    assert all(total == len(expected) for _, total in seen[1:])
