"""Container starts rescan the library once after the scanner's rules change."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.utils import timezone
from procrastinate.contrib.django.models import ProcrastinateJob

from library import scanner
from library.management.commands.rescan_if_rules_changed import (
    RULES_FINGERPRINT_SETTING,
)
from library.models import ROM, Game, ROMSet, ScanJob, ScanPath, Setting, System
from library.queues import PRIORITY_BULK, PRIORITY_LOW
from library.scanner import (
    CLASSIFICATION_SYSTEM_FIELDS,
    classification_rules_fingerprint,
)
from library.system_loader import get_systems_config
from library.tasks import check_scheduled_scans, run_scan

GENESIS = {
    "name": "Sega Genesis",
    "slug": "genesis",
    "extensions": [".gen", ".md"],
    "exclusive_extensions": [".gen", ".md"],
    "folder_names": ["Genesis", "MD"],
    "screenscraper_ids": [1],
}
CPS1 = {
    "name": "Capcom Play System 1",
    "slug": "cps1",
    "extensions": [],
    "exclusive_extensions": [],
    "folder_names": ["CPS1"],
    "archive_as_rom": True,
    "screenscraper_ids": [6],
}

# systems.json fields the scanner never reads: editing them needs no rescan.
IGNORED_SYSTEM_FIELDS = {"screenscraper_ids", "skip_checksum"}


@pytest.fixture
def rules(monkeypatch):
    """Point the fingerprint at editable copies of its config inputs."""
    state = SimpleNamespace(
        systems=[deepcopy(GENESIS), deepcopy(CPS1)],
        non_rom_extensions={".txt", ".nfo"},
        non_rom_filenames={"readme"},
    )
    monkeypatch.setattr(scanner, "get_systems_config", lambda: deepcopy(state.systems))
    monkeypatch.setattr(
        scanner, "load_non_rom_extensions", lambda: set(state.non_rom_extensions)
    )
    monkeypatch.setattr(
        scanner, "load_non_rom_filenames", lambda: set(state.non_rom_filenames)
    )
    return state


def _add_alias(state):
    state.systems[0]["folder_names"].append("Mega Drive")


def _add_extension(state):
    state.systems[0]["extensions"].append(".bin")


def _add_exclusive_extension(state):
    state.systems[0]["exclusive_extensions"].append(".smd")


def _treat_archives_as_roms(state):
    state.systems[0]["archive_as_rom"] = True


def _stop_treating_archives_as_roms(state):
    state.systems[1]["archive_as_rom"] = False


def _rename(state):
    # The scanner walks systems in name order, which settles an exclusive
    # extension two systems both claim.
    state.systems[0]["name"] = "Mega Drive"


def _add_system(state):
    state.systems.append(
        {
            "name": "Game Boy",
            "slug": "gb",
            "extensions": [".gb"],
            "exclusive_extensions": [".gb"],
            "folder_names": ["GB"],
        }
    )


def _remove_system(state):
    state.systems.pop()


def _add_non_rom_extension(state):
    state.non_rom_extensions.add(".spc")


def _add_non_rom_filename(state):
    state.non_rom_filenames.add("license")


def _change_screenscraper_ids(state):
    state.systems[0]["screenscraper_ids"] = [1, 57]


def _skip_checksum(state):
    state.systems[0]["skip_checksum"] = True


def _reorder_aliases(state):
    state.systems[0]["folder_names"].reverse()


def _reorder_systems(state):
    state.systems.reverse()


def _spell_out_defaults(state):
    state.systems[0]["archive_as_rom"] = False
    state.systems[1]["exclusive_extensions"] = []


class TestClassificationRulesFingerprint:
    def test_is_stable(self, rules):
        assert classification_rules_fingerprint() == classification_rules_fingerprint()

    @pytest.mark.parametrize(
        "edit",
        [
            _add_alias,
            _add_extension,
            _add_exclusive_extension,
            _treat_archives_as_roms,
            _stop_treating_archives_as_roms,
            _rename,
            _add_system,
            _remove_system,
            _add_non_rom_extension,
            _add_non_rom_filename,
        ],
    )
    def test_changes_with_a_classification_input(self, rules, edit):
        before = classification_rules_fingerprint()
        edit(rules)
        assert classification_rules_fingerprint() != before

    @pytest.mark.parametrize(
        "edit",
        [
            _change_screenscraper_ids,
            _skip_checksum,
            _reorder_aliases,
            _reorder_systems,
            _spell_out_defaults,
        ],
    )
    def test_ignores_edits_that_cannot_change_a_scan(self, rules, edit):
        before = classification_rules_fingerprint()
        edit(rules)
        assert classification_rules_fingerprint() == before

    def test_changes_with_the_scanner_rules_version(self, rules, monkeypatch):
        before = classification_rules_fingerprint()
        monkeypatch.setattr(
            scanner, "SCANNER_RULES_VERSION", scanner.SCANNER_RULES_VERSION + 1
        )
        assert classification_rules_fingerprint() != before

    def test_every_systems_json_field_is_classified_or_ignored(self):
        """A new systems.json field must be judged: rescan-relevant or not."""
        fields = {key for system in get_systems_config() for key in system}
        unjudged = fields - set(CLASSIFICATION_SYSTEM_FIELDS) - IGNORED_SYSTEM_FIELDS
        assert not unjudged

    def test_reads_the_shipped_config(self):
        fingerprint = classification_rules_fingerprint()
        assert len(fingerprint) == 64
        int(fingerprint, 16)


def _queued_scans() -> list[tuple]:
    """(path, use_hasheous, fetch_metadata, task priority) of each ScanJob."""
    scans = []
    for scan_job in ScanJob.objects.order_by("path"):
        task = ProcrastinateJob.objects.get(pk=int(scan_job.task_id))
        assert task.task_name == "library.tasks.run_scan"
        assert task.status == "todo"
        assert task.args == {"scan_job_id": scan_job.pk}
        scans.append(
            (
                scan_job.path,
                scan_job.use_hasheous,
                scan_job.fetch_metadata,
                task.priority,
            )
        )
    return scans


def _rescan_if_rules_changed() -> None:
    call_command("rescan_if_rules_changed")


@pytest.mark.django_db
class TestRescanIfRulesChanged:
    def test_first_run_rescans_every_path_with_its_options(self):
        ScanPath.objects.create(path="/roms/a", use_hasheous=True, fetch_metadata=True)
        ScanPath.objects.create(
            path="/roms/b", use_hasheous=False, fetch_metadata=False
        )

        _rescan_if_rules_changed()

        assert _queued_scans() == [
            ("/roms/a", True, True, PRIORITY_BULK),
            ("/roms/b", False, False, PRIORITY_BULK),
        ]
        assert ScanJob.objects.filter(status=ScanJob.STATUS_PENDING).count() == 2
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    def test_changed_rules_rescan(self):
        ScanPath.objects.create(path="/roms")
        Setting.set(RULES_FINGERPRINT_SETTING, "rules-of-the-previous-release")

        _rescan_if_rules_changed()

        assert [scan[0] for scan in _queued_scans()] == ["/roms"]
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    def test_second_run_queues_nothing(self):
        ScanPath.objects.create(path="/roms")

        _rescan_if_rules_changed()
        ScanJob.objects.update(status=ScanJob.STATUS_COMPLETED)
        _rescan_if_rules_changed()

        assert ScanJob.objects.count() == 1

    def test_unchanged_rules_queue_nothing(self):
        ScanPath.objects.create(path="/roms")
        Setting.set(RULES_FINGERPRINT_SETTING, classification_rules_fingerprint())

        _rescan_if_rules_changed()

        assert not ScanJob.objects.exists()

    @pytest.mark.parametrize("status", [ScanJob.STATUS_PENDING, ScanJob.STATUS_RUNNING])
    def test_skips_paths_with_an_active_scan(self, status):
        ScanPath.objects.create(path="/roms/busy")
        ScanPath.objects.create(path="/roms/idle")
        busy = ScanJob.objects.create(path="/roms/busy", status=status)

        _rescan_if_rules_changed()

        queued = ScanJob.objects.exclude(pk=busy.pk)
        assert [(job.path, bool(job.task_id)) for job in queued] == [
            ("/roms/idle", True)
        ]
        assert list(ScanJob.objects.filter(path="/roms/busy")) == [busy]
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    def test_rescans_a_path_whose_running_scan_lost_its_worker(self):
        """A scan the previous container's dead worker held is not active."""
        ScanPath.objects.create(path="/roms")
        dead = ScanJob.objects.create(
            path="/roms", status=ScanJob.STATUS_RUNNING, task_id="987654321"
        )

        _rescan_if_rules_changed()

        dead.refresh_from_db()
        assert dead.status == ScanJob.STATUS_FAILED
        assert ScanJob.objects.filter(
            path="/roms", status=ScanJob.STATUS_PENDING
        ).exists()

    def test_without_scan_paths_only_stores_the_fingerprint(self):
        _rescan_if_rules_changed()

        assert not ScanJob.objects.exists()
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    def test_failure_queues_nothing_and_retries_next_start(self):
        ScanPath.objects.create(path="/roms/a")
        ScanPath.objects.create(path="/roms/b")

        with patch(
            "library.tasks.enqueue_job",
            side_effect=[None, RuntimeError("queue unavailable")],
        ):
            with pytest.raises(RuntimeError):
                _rescan_if_rules_changed()

        assert not ScanJob.objects.exists()
        assert Setting.get(RULES_FINGERPRINT_SETTING) is None

    def test_logs_what_it_queued(self):
        ScanPath.objects.create(path="/roms")

        with patch(
            "library.management.commands.rescan_if_rules_changed.logger"
        ) as logger:
            _rescan_if_rules_changed()
            _rescan_if_rules_changed()

        messages = [call.args[0] % call.args[1:] for call in logger.info.mock_calls]
        assert any("/roms" in message for message in messages)
        assert "unchanged" in messages[-1]

    def test_rule_rescan_of_an_empty_mount_deletes_nothing(self, tmp_path):
        """Container start is when a NAS may not be mounted yet."""
        system = System.objects.create(
            name="Rules Test",
            slug="rules-test",
            extensions=[".test"],
            exclusive_extensions=[".test"],
            folder_names=["test"],
        )
        mount = tmp_path / "nas"
        mount.mkdir()  # mount point exists, the share is not mounted
        ScanPath.objects.create(path=str(mount))
        game = Game.objects.create(name="Kept", system=system)
        rom_set = ROMSet.objects.create(game=game, region="")
        ROM.objects.create(
            rom_set=rom_set,
            file_path=str(mount / "test" / "Kept.test"),
            file_name="Kept.test",
            file_size=1,
        )

        _rescan_if_rules_changed()
        scan_job = ScanJob.objects.get(path=str(mount))
        context = MagicMock()
        context.should_abort.return_value = False
        run_scan.func(context, scan_job.pk)

        scan_job.refresh_from_db()
        assert scan_job.status == ScanJob.STATUS_COMPLETED
        assert scan_job.deleted_roms == 0
        assert "mounted" in scan_job.errors[0]
        assert ROM.objects.filter(rom_set__game=game).exists()


def _queued_paths() -> list[str]:
    """Paths of the scans the command queued (they have a task)."""
    return list(
        ScanJob.objects.exclude(task_id=None)
        .order_by("path")
        .values_list("path", flat=True)
    )


def _active_scan(path: str, status: str = ScanJob.STATUS_RUNNING) -> ScanJob:
    """A scan the command did not queue (no task of its own here)."""
    return ScanJob.objects.create(path=path, status=status)


@pytest.mark.django_db
class TestNestedScanPaths:
    """No two scans over the same files run at once because of the command."""

    @pytest.mark.parametrize("root", ["/roms", "/roms/"])
    def test_queues_only_the_outermost_path(self, root):
        ScanPath.objects.create(path=root, use_hasheous=False, fetch_metadata=True)
        ScanPath.objects.create(path="/roms/snes", fetch_metadata=False)
        ScanPath.objects.create(path="/roms/gba/hacks")

        _rescan_if_rules_changed()

        assert _queued_scans() == [(root, False, True, PRIORITY_BULK)]
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    def test_a_sibling_sharing_a_name_prefix_is_not_nested(self):
        ScanPath.objects.create(path="/a/b")
        ScanPath.objects.create(path="/a/bc")

        _rescan_if_rules_changed()

        assert _queued_paths() == ["/a/b", "/a/bc"]

    @pytest.mark.parametrize("scanning", ["/data/roms", "/data"])
    @pytest.mark.parametrize("status", [ScanJob.STATUS_PENDING, ScanJob.STATUS_RUNNING])
    def test_an_active_scan_at_or_above_a_path_covers_it(self, scanning, status):
        ScanPath.objects.create(path="/data/roms")
        ScanPath.objects.create(path="/data/roms/snes")
        ScanPath.objects.create(path="/other")
        _active_scan(scanning, status)

        _rescan_if_rules_changed()

        assert _queued_paths() == ["/other"]
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    @pytest.mark.parametrize("scanning", ["/roms/snes", "/roms/gba/hacks"])
    def test_an_active_scan_inside_a_path_holds_it_until_the_next_start(self, scanning):
        ScanPath.objects.create(path="/roms")
        ScanPath.objects.create(path="/roms/snes")
        ScanPath.objects.create(path="/other")
        inner = _active_scan(scanning)

        _rescan_if_rules_changed()

        assert _queued_paths() == ["/other"]
        assert Setting.get(RULES_FINGERPRINT_SETTING) is None

        inner.status = ScanJob.STATUS_COMPLETED
        inner.save()
        _rescan_if_rules_changed()  # /other's rescan is still pending
        _rescan_if_rules_changed()

        assert _queued_paths() == ["/other", "/roms"]
        assert Setting.get(RULES_FINGERPRINT_SETTING) == (
            classification_rules_fingerprint()
        )

    def test_logs_which_paths_it_held_back_and_why(self):
        ScanPath.objects.create(path="/roms")
        ScanPath.objects.create(path="/roms/snes")
        ScanPath.objects.create(path="/covered")
        _active_scan("/covered")
        _active_scan("/roms/gba")

        with patch(
            "library.management.commands.rescan_if_rules_changed.logger"
        ) as logger:
            _rescan_if_rules_changed()

        messages = "\n".join(
            call.args[0] % call.args[1:] for call in logger.info.mock_calls
        )
        assert "/roms/snes on their own: inside /roms" in messages
        assert "/covered: the pending or running scan of /covered/" in messages
        assert "/roms yet: a scan of /roms/gba/ inside it" in messages
        assert "retrying on the next start" in messages


@pytest.mark.django_db
def test_scheduled_scans_queue_due_idle_paths_with_their_options():
    ScanPath.objects.create(path="/roms/due", schedule_enabled=True, use_hasheous=False)
    ScanPath.objects.create(path="/roms/busy", schedule_enabled=True)
    ScanJob.objects.create(path="/roms/busy", status=ScanJob.STATUS_RUNNING)
    ScanPath.objects.create(
        path="/roms/fresh", schedule_enabled=True, last_scanned=timezone.now()
    )
    ScanPath.objects.create(path="/roms/manual")

    result = check_scheduled_scans.func(timestamp=0)

    assert result == {"scans_triggered": 1}
    scan_job = ScanJob.objects.get(path="/roms/due")
    task = ProcrastinateJob.objects.get(pk=int(scan_job.task_id))
    assert (scan_job.use_hasheous, scan_job.fetch_metadata) == (False, True)
    assert (task.task_name, task.priority) == ("library.tasks.run_scan", PRIORITY_LOW)
    assert task.args == {"scan_job_id": scan_job.pk}
