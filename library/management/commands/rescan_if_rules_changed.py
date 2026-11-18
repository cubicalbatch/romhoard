"""Rescan the library once after the scanner's classification rules change.

New folder aliases, extensions or detection code only reach files already on
disk through a rescan, and scheduled scans are off by default. Container
startup runs this command so an upgrade applies its rules without user
action: when classification_rules_fingerprint() differs from the one last
applied, every saved path gets a low-priority rescan.

No two scans over the same files run at once because of this command:

- Only outermost saved paths are queued; a path inside another saved path
  is covered by that path's rescan.
- A pending or running scan of an outermost path or of a folder above it
  already covers it, so it is not queued again.
- A pending or running scan of a folder inside an outermost path covers
  only part of it. The path is not queued and the new fingerprint is not
  stored, so the next start queues it once that scan is done.
"""

import logging
import os

from django.core.management.base import BaseCommand
from django.db import transaction

from library.job_cleanup import mark_orphaned_jobs
from library.models import ScanJob, ScanPath, Setting
from library.queues import PRIORITY_BULK
from library.scanner import classification_rules_fingerprint
from library.tasks import ACTIVE_SCAN_STATUSES, queue_path_scan

logger = logging.getLogger(__name__)

# Setting holding the fingerprint of the rules the library was last rescanned with
RULES_FINGERPRINT_SETTING = "scanner_rules_fingerprint"


def _tree(path: str) -> str:
    """Return a normalized absolute path ending in a separator.

    A path lies inside another exactly when its tree starts with the other's
    tree; the separator keeps /a/bc out of /a/b.
    """
    return os.path.join(os.path.normpath(os.path.abspath(path)), "")


def _group_by_outermost(
    scan_paths: list[ScanPath],
) -> list[tuple[ScanPath, list[ScanPath]]]:
    """Group saved paths under the outermost saved path containing them.

    Sorted trees list every path right after the outermost path above it,
    so each path is either nested in the last group's root or a new root.

    Returns:
        (outermost path, the saved paths nested inside it) pairs.
    """
    groups: list[tuple[ScanPath, list[ScanPath]]] = []
    for scan_path in sorted(scan_paths, key=lambda p: _tree(p.path)):
        if groups and _tree(scan_path.path).startswith(_tree(groups[-1][0].path)):
            groups[-1][1].append(scan_path)
        else:
            groups.append((scan_path, []))
    return groups


def queue_rule_rescans() -> bool:
    """Queue a rescan of each outermost saved path no active scan touches.

    Returns:
        True when every saved path is now queued or covered by an active
        scan; False when an active scan inside a saved path held it back.
    """
    active = [
        _tree(path)
        for path in ScanJob.objects.filter(status__in=ACTIVE_SCAN_STATUSES).values_list(
            "path", flat=True
        )
    ]
    complete = True
    queued = []
    for root, nested in _group_by_outermost(list(ScanPath.objects.all())):
        tree = _tree(root.path)
        covering = next((scan for scan in active if tree.startswith(scan)), None)
        inside = next((scan for scan in active if scan.startswith(tree)), None)
        if covering:
            logger.info(
                "Not rescanning %s: the pending or running scan of %s covers it",
                root.path,
                covering,
            )
        elif inside:
            complete = False
            logger.info(
                "Not rescanning %s yet: a scan of %s inside it is pending or "
                "running; retrying on the next start",
                root.path,
                inside,
            )
        else:
            queue_path_scan(root, priority=PRIORITY_BULK)
            queued.append(root.path)
        if nested:
            logger.info(
                "Not rescanning %s on their own: inside %s",
                ", ".join(scan_path.path for scan_path in nested),
                root.path,
            )

    logger.info(
        "Scanner rules changed; queued a rescan of %d path(s): %s",
        len(queued),
        ", ".join(queued) or "none",
    )
    return complete


class Command(BaseCommand):
    help = (
        "Queue a rescan of every saved path if the scanner's classification "
        "rules changed since the last run"
    )

    def handle(self, *args, **options) -> None:
        fingerprint = classification_rules_fingerprint()
        if Setting.get(RULES_FINGERPRINT_SETTING) == fingerprint:
            logger.info("Scanner rules unchanged; no rescan needed")
            return

        # Fail scans whose worker died (e.g. with the previous container) so
        # they do not count as active below. A worker killed less than
        # LIVE_WORKER_WINDOW ago still looks alive; its path is skipped.
        mark_orphaned_jobs()

        # All or nothing: a failure leaves the old fingerprint, so the next
        # start retries instead of skipping paths.
        with transaction.atomic():
            if queue_rule_rescans():
                Setting.set(RULES_FINGERPRINT_SETTING, fingerprint)
