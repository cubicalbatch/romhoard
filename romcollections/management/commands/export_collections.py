"""Management command to export all collections as ZIP or JSON files."""

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from romcollections.cover_utils import atomic_write_bytes
from romcollections.models import Collection
from romcollections.serializers import export_collection as serialize_export
from romcollections.tasks import write_collection_export_zip


class Command(BaseCommand):
    help = "Export all collections as ZIP files with images"

    def add_arguments(self, parser):
        parser.add_argument(
            "output_dir",
            nargs="?",
            default="./collection_exports",
            help="Directory to save exported ZIP files (default: ./collection_exports)",
        )
        parser.add_argument(
            "--creator",
            help="Only export collections by this creator",
        )
        parser.add_argument(
            "--with-images",
            action="store_true",
            help="Include game images in the export",
        )
        parser.add_argument(
            "--json-only",
            action="store_true",
            help="Export as JSON files only (no ZIP, no images)",
        )

    def handle(self, *args, **options):
        output_dir = Path(options["output_dir"])
        creator_filter = options["creator"]
        with_images = options["with_images"]
        json_only = options["json_only"]

        output_dir.mkdir(parents=True, exist_ok=True)
        self.stdout.write(f"Exporting to: {output_dir.absolute()}")

        collections = Collection.objects.all()
        if creator_filter:
            collections = collections.filter(creator=creator_filter)

        if not collections:
            raise CommandError("No collections found to export")

        self.stdout.write(f"Found {collections.count()} collection(s) to export")
        self.stdout.write("")

        exported = 0
        failed = 0

        for collection in collections:
            try:
                if json_only:
                    self._export_json(collection, output_dir)
                elif with_images:
                    self._export_with_images(collection, output_dir)
                else:
                    self._export_basic_zip(collection, output_dir)
                exported += 1
            except Exception as e:
                failed += 1
                self.stderr.write(
                    self.style.ERROR(f"  Failed to export {collection.slug}: {e}")
                )

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(f"Successfully exported {exported} collection(s)")
        )
        if failed:
            self.stdout.write(self.style.ERROR(f"Failed: {failed} collection(s)"))

    def _export_json(self, collection: Collection, output_dir: Path) -> None:
        """Export collection as an atomically written JSON file."""
        data = serialize_export(collection)
        filename = f"{collection.creator}_{collection.slug}.json"
        filepath = output_dir / filename

        payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        atomic_write_bytes(filepath, payload)
        self.stdout.write(f"  {filename}")

    def _export_basic_zip(self, collection: Collection, output_dir: Path) -> None:
        """Export collection as ZIP with JSON and cover only."""
        filename = f"{collection.creator}_{collection.slug}.zip"
        filepath = output_dir / filename

        write_collection_export_zip(collection, filepath, include_images=False)
        self.stdout.write(f"  {filename}")

    def _export_with_images(self, collection: Collection, output_dir: Path) -> None:
        """Export collection as ZIP with JSON, game metadata, and all game images."""
        filename = f"{collection.creator}_{collection.slug}_with_images.zip"
        filepath = output_dir / filename

        write_collection_export_zip(collection, filepath, include_images=True)
        self.stdout.write(f"  {filename}")
