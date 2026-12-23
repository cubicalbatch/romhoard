"""Django signals for romcollections app."""

import shutil
from functools import partial
from pathlib import Path

from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from library.queues import PRIORITY_LOW, enqueue_job

from .models import Collection, ExportJob
from .tasks import _get_exports_dir, create_collection_export


@receiver(post_delete, sender=Collection)
def cleanup_collection_cover(sender, instance, **kwargs):
    """Delete the collection's cover file after the delete commits.

    A rolled-back delete keeps its cover.
    """
    if instance.cover_image_path:
        transaction.on_commit(partial(_delete_unused_cover, instance.cover_image_path))


def _delete_unused_cover(cover_image_path: str) -> None:
    """Delete a cover file, and its emptied folder, unless a collection uses it."""
    if Collection.objects.filter(cover_image_path=cover_image_path).exists():
        return
    cover_path = Path(cover_image_path)
    try:
        cover_path.unlink(missing_ok=True)
        if cover_path.parent.exists() and not any(cover_path.parent.iterdir()):
            cover_path.parent.rmdir()
    except OSError:
        pass  # Best effort cleanup


@receiver(post_delete, sender=Collection)
def cleanup_collection_exports(sender, instance, **kwargs):
    """Remove the collection's export directory after the delete commits."""
    if instance.pk is None:
        return
    export_dir = _get_exports_dir() / str(instance.pk)
    transaction.on_commit(lambda d=export_dir: shutil.rmtree(d, ignore_errors=True))


@receiver(pre_save, sender=Collection)
def track_is_public_change(sender, instance, raw=False, **kwargs):
    """Snapshot previous ``is_public`` value from the DB before saving."""
    if raw:
        return
    if instance.pk is None:
        instance._was_public = False
        return
    previous = (
        Collection.objects.filter(pk=instance.pk)
        .values_list("is_public", flat=True)
        .first()
    )
    instance._was_public = bool(previous) if previous is not None else False


@receiver(post_save, sender=Collection)
def trigger_export_on_save(
    sender, instance, created, update_fields, raw=False, **kwargs
):
    """Trigger export generation only when a collection transitions to public.

    Fires on creation with ``is_public=True`` or an actual ``False -> True``
    transition of ``is_public``, provided the collection has entries and no
    pending or running ``ExportJob`` already exists.
    """
    if raw or not instance.is_public:
        return
    if update_fields is not None and "is_public" not in update_fields:
        return

    was_public = getattr(instance, "_was_public", False)
    if not created and was_public:
        return

    if not instance.entries.exists():
        return

    with transaction.atomic():
        if ExportJob.objects.filter(
            collection=instance,
            status__in=[ExportJob.STATUS_PENDING, ExportJob.STATUS_RUNNING],
        ).exists():
            return

        job = ExportJob.objects.create(
            collection=instance,
            task_id=None,
        )
        enqueue_job(
            job,
            create_collection_export.configure(priority=PRIORITY_LOW),
            export_job_id=job.pk,
        )
