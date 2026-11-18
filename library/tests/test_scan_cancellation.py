"""Cancelling a scan stops the real scanner promptly, archives included."""

import zipfile
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from procrastinate.exceptions import JobAborted

from library import scanner
from library.models import ROM, Game, GameImage, ROMSet, ScanJob, System
from library.scanner import scan_directory
from library.system_loader import sync_systems
from library.tasks import run_scan


@pytest.fixture
def gba(db) -> System:
    sync_systems()
    return System.objects.get(slug="gba")


@pytest.fixture
def report_every_file(monkeypatch):
    """Report progress (and so check for aborts) on every file."""
    monkeypatch.setattr(scanner, "PROGRESS_INTERVAL_SECONDS", 0)


@pytest.fixture
def scanner_log_error():
    """Capture scanner error logs (the `library` logger does not propagate)."""
    with patch.object(scanner.logger, "error") as log_error:
        yield log_error


class AbortingCallback:
    """Progress callback that raises JobAborted once `should_abort` says so.

    Attributes:
        calls: Progress dicts received, the aborting call included
        aborted_at: Index in `calls` of the call that raised, or None
    """

    def __init__(self, should_abort: Callable[[list[dict]], bool]) -> None:
        self.should_abort = should_abort
        self.calls: list[dict] = []
        self.aborted_at: int | None = None

    def __call__(self, data: dict) -> None:
        self.calls.append(data)
        if self.should_abort(self.calls):
            if self.aborted_at is None:
                self.aborted_at = len(self.calls) - 1
            raise JobAborted()


def after_calls(count: int) -> Callable[[list[dict]], bool]:
    """Abort on the `count`-th progress report."""
    return lambda calls: len(calls) >= count


def make_single_rom_zips(folder: Path, count: int) -> None:
    """Write `count` No-Intro style zips, each holding one GBA ROM."""
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        with zipfile.ZipFile(folder / f"Zip Game {i:02d} (USA).zip", "w") as zf:
            zf.writestr(f"Zip Game {i:02d} (USA).gba", f"zip rom {i}".encode())


def make_plain_roms(folder: Path, count: int, prefix: str = "Loose Game") -> None:
    """Write `count` uncompressed GBA ROMs."""
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (folder / f"{prefix} {i:02d} (USA).gba").write_bytes(f"rom {i}".encode())


class TestScanDirectoryAbort:
    """JobAborted raised by the progress callback stops scan_directory."""

    def test_abort_in_zip_folder_stops_scan(
        self, gba, tmp_path, report_every_file, scanner_log_error
    ):
        """Cancelling a folder of single-ROM zips stops it within a file."""
        make_single_rom_zips(tmp_path / "GBA", 40)
        callback = AbortingCallback(after_calls(5))

        with pytest.raises(JobAborted):
            scan_directory(
                str(tmp_path), progress_callback=callback, fetch_metadata=False
            )

        # The aborting report is the last one: nothing kept walking afterward.
        assert callback.aborted_at == len(callback.calls) - 1
        assert ROM.objects.count() < 5
        scanner_log_error.assert_not_called()  # No "Failed to process" archive

    def test_abort_mid_archive_rolls_archive_back(
        self, gba, tmp_path, report_every_file, scanner_log_error
    ):
        """An archive cancelled halfway leaves none of its ROMs and no error."""
        folder = tmp_path / "GBA"
        folder.mkdir()
        with zipfile.ZipFile(folder / "Compilation.zip", "w") as zf:
            for name in ("Alpha", "Bravo", "Charlie", "Delta", "Echo"):
                zf.writestr(f"{name} (USA).gba", f"{name} data".encode())
        # Abort once the archive has written part of its ROMs.
        callback = AbortingCallback(lambda calls: ROM.objects.exists())

        with pytest.raises(JobAborted):
            scan_directory(
                str(tmp_path), progress_callback=callback, fetch_metadata=False
            )

        assert callback.aborted_at == len(callback.calls) - 1
        assert not ROM.objects.exists()
        assert not ROMSet.objects.exists()
        assert not Game.objects.exists()
        scanner_log_error.assert_not_called()

    def test_abort_in_mixed_folder_stops_scan(
        self, gba, tmp_path, report_every_file, scanner_log_error
    ):
        """Zips and loose ROMs side by side: the scan stops either way."""
        make_single_rom_zips(tmp_path / "GBA", 20)
        make_plain_roms(tmp_path / "GBA", 20)
        callback = AbortingCallback(after_calls(8))

        with pytest.raises(JobAborted):
            scan_directory(
                str(tmp_path), progress_callback=callback, fetch_metadata=False
            )

        assert callback.aborted_at == len(callback.calls) - 1
        assert ROM.objects.count() < 8
        scanner_log_error.assert_not_called()

    def test_abort_during_image_matching_stops_scan(
        self, gba, tmp_path, report_every_file
    ):
        """Image matching after the walk checks for aborts too."""
        folder = tmp_path / "GBA"
        make_plain_roms(folder, 20, prefix="Pic Game")
        for i in range(20):
            (folder / f"Pic Game {i:02d}.png").write_bytes(b"png")
        callback = AbortingCallback(lambda calls: GameImage.objects.count() >= 5)

        with pytest.raises(JobAborted):
            scan_directory(
                str(tmp_path), progress_callback=callback, fetch_metadata=False
            )

        assert callback.aborted_at == len(callback.calls) - 1
        assert GameImage.objects.count() == 5

    def test_aborted_scan_keeps_stored_roms(self, gba, tmp_path, report_every_file):
        """Cleanup of missing ROMs never runs for a cancelled scan."""
        make_single_rom_zips(tmp_path / "GBA", 10)
        game = Game.objects.create(name="Gone", system=gba)
        rom_set = ROMSet.objects.create(game=game, region="USA")
        missing = ROM.objects.create(
            rom_set=rom_set,
            file_path=str(tmp_path / "GBA" / "Gone (USA).gba"),
            file_name="Gone (USA).gba",
            file_size=3,
        )

        with pytest.raises(JobAborted):
            scan_directory(
                str(tmp_path),
                progress_callback=AbortingCallback(after_calls(3)),
                fetch_metadata=False,
            )

        assert ROM.objects.filter(pk=missing.pk).exists()


class TestScanProgressReporting:
    """Progress reports are throttled on time, not on the file counter."""

    def test_zip_folder_reports_first_file_then_throttles(self, gba, tmp_path):
        """With a long interval only the first file and the cleanup report."""
        make_single_rom_zips(tmp_path / "GBA", 25)
        callback = MagicMock()

        with patch.object(scanner, "PROGRESS_INTERVAL_SECONDS", 3600):
            result = scan_directory(
                str(tmp_path), progress_callback=callback, fetch_metadata=False
            )

        assert result["added"] == 25
        reports = [call.args[0] for call in callback.call_args_list]
        assert len(reports) == 2
        assert reports[0]["files_processed"] == 1
        assert reports[-1]["current_directory"] == "(cleaning up)"
        assert reports[-1]["roms_found"] == 25

    def test_zip_folder_reports_every_file_when_due(
        self, gba, tmp_path, report_every_file
    ):
        """Each zip gives the callback a chance to run (and abort)."""
        make_single_rom_zips(tmp_path / "GBA", 25)
        callback = MagicMock()

        scan_directory(str(tmp_path), progress_callback=callback, fetch_metadata=False)

        # At least one report per zip, plus the cleanup report.
        assert callback.call_count >= 26


class TestRunScanCancellation:
    """run_scan with the real scanner ends CANCELLED when aborted."""

    def test_abort_in_zip_folder_cancels_scan_job(
        self, gba, tmp_path, report_every_file
    ):
        make_single_rom_zips(tmp_path / "GBA", 40)
        job = ScanJob.objects.create(
            path=str(tmp_path), task_id="901", fetch_metadata=False
        )
        checks = []

        def should_abort() -> bool:
            checks.append(True)
            return len(checks) >= 4

        context = MagicMock()
        context.should_abort.side_effect = should_abort

        with pytest.raises(JobAborted):
            run_scan(context, job.pk)

        job.refresh_from_db()
        assert job.status == ScanJob.STATUS_CANCELLED
        assert job.completed_at is not None
        assert job.errors == []
        # The worker stopped at the abort instead of walking the whole folder.
        assert len(checks) == 4
        assert ROM.objects.count() < 4
