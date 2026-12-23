from django.contrib import admin

from .models import (
    DownloadJob,
    Game,
    GameImage,
    Genre,
    HasheousCache,
    ImageMigrationJob,
    MetadataBatch,
    MetadataJob,
    ROM,
    ROMSet,
    ScanJob,
    ScanPath,
    ScreenScraperLookupCache,
    SendJob,
    Setting,
    System,
    SystemMetadataJob,
    UploadJob,
)


@admin.register(Genre)
class GenreAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "game_count"]
    search_fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name",)}

    @admin.display(description="Games")
    def game_count(self, obj):
        return obj.games.count()


@admin.register(System)
class SystemAdmin(admin.ModelAdmin):
    list_display = ["name", "slug", "extensions"]
    search_fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = ["name", "system", "romset_count", "created_at"]
    list_filter = ["system"]
    list_select_related = ["system"]
    search_fields = ["name"]
    raw_id_fields = ["default_rom_set"]

    @admin.display(description="ROM Sets")
    def romset_count(self, obj):
        return obj.rom_sets.count()


@admin.register(ROMSet)
class ROMSetAdmin(admin.ModelAdmin):
    list_display = [
        "__str__",
        "game",
        "region",
        "revision",
        "rom_count",
        "is_multi_disc",
    ]
    list_filter = ["game__system", "region"]
    list_select_related = ["game", "game__system"]
    search_fields = ["game__name", "region", "revision"]
    raw_id_fields = ["game"]

    @admin.display(description="ROM Count")
    def rom_count(self, obj):
        return obj.rom_count


@admin.register(ROM)
class ROMAdmin(admin.ModelAdmin):
    list_display = ["file_name", "get_game", "rom_number", "disc"]
    list_filter = ["rom_set__game__system"]
    list_select_related = ["rom_set", "rom_set__game", "rom_set__game__system"]
    search_fields = ["file_name", "rom_set__game__name", "rom_number"]
    raw_id_fields = ["rom_set"]

    @admin.display(description="Game", ordering="rom_set__game")
    def get_game(self, obj):
        return obj.game


@admin.register(GameImage)
class GameImageAdmin(admin.ModelAdmin):
    list_display = ["file_name", "game", "file_size", "created_at"]
    list_filter = ["game__system"]
    list_select_related = ["game", "game__system"]
    search_fields = ["file_name", "game__name"]
    raw_id_fields = ["game"]


@admin.register(ScanPath)
class ScanPathAdmin(admin.ModelAdmin):
    list_display = ["path", "last_scanned", "created_at"]
    search_fields = ["path"]


@admin.register(Setting)
class SettingAdmin(admin.ModelAdmin):
    list_display = ["key", "value"]
    search_fields = ["key"]

    def save_model(self, request, obj, form, change):
        """Route saves through Setting.set() so sensitive keys are encrypted."""
        from .crypto import is_sensitive_key

        value = obj.value
        if (
            is_sensitive_key(obj.key)
            and isinstance(value, str)
            and value.startswith("enc:")
        ):
            super().save_model(request, obj, form, change)
            return

        if change and obj.pk is not None:
            existing = Setting.objects.filter(pk=obj.pk).first()
            if existing is not None and existing.key != obj.key:
                existing.delete()

        saved = Setting.set(obj.key, value)
        obj.pk = saved.pk
        obj.value = saved.value


@admin.register(ScanJob)
class ScanJobAdmin(admin.ModelAdmin):
    list_display = ["path", "status", "started_at", "completed_at", "added", "skipped"]
    list_filter = ["status"]
    search_fields = ["path"]
    readonly_fields = ["task_id", "started_at", "completed_at"]


@admin.register(DownloadJob)
class DownloadJobAdmin(admin.ModelAdmin):
    list_display = [
        "system_slug",
        "status",
        "games_total",
        "games_included",
        "created_at",
    ]
    list_filter = ["status", "system_slug"]
    raw_id_fields = ["rom_set"]
    readonly_fields = ["task_id", "created_at", "completed_at", "expires_at"]


@admin.register(SendJob)
class SendJobAdmin(admin.ModelAdmin):
    list_display = [
        "device",
        "status",
        "files_total",
        "files_uploaded",
        "files_skipped",
        "files_failed",
        "created_at",
    ]
    list_filter = ["status"]
    list_select_related = ["device"]
    readonly_fields = ["task_id", "created_at", "started_at", "completed_at"]
    raw_id_fields = ["device"]


@admin.register(UploadJob)
class UploadJobAdmin(admin.ModelAdmin):
    list_display = [
        "status",
        "files_total",
        "files_uploaded",
        "games_added",
        "games_skipped",
        "games_failed",
        "created_at",
        "completed_at",
    ]
    list_filter = ["status"]
    readonly_fields = [
        "task_id",
        "created_at",
        "updated_at",
        "upload_completed_at",
        "completed_at",
    ]


@admin.register(ImageMigrationJob)
class ImageMigrationJobAdmin(admin.ModelAdmin):
    list_display = [
        "action",
        "status",
        "total_images",
        "processed_images",
        "failed_images",
        "created_at",
        "completed_at",
    ]
    list_filter = ["status", "action"]
    search_fields = ["old_path", "new_path"]
    readonly_fields = ["task_id", "created_at", "started_at", "completed_at"]


@admin.register(MetadataBatch)
class MetadataBatchAdmin(admin.ModelAdmin):
    list_display = [
        "system_slug",
        "status",
        "total_count",
        "completed_count",
        "matched_count",
        "created_at",
        "completed_at",
    ]
    list_filter = ["status", "system_slug"]
    readonly_fields = ["task_id", "created_at", "started_at", "completed_at"]


@admin.register(MetadataJob)
class MetadataJobAdmin(admin.ModelAdmin):
    list_display = [
        "game",
        "batch",
        "status",
        "matched",
        "images_downloaded",
        "created_at",
    ]
    list_filter = ["status", "matched"]
    list_select_related = ["game", "game__system", "batch"]
    readonly_fields = ["task_id", "created_at", "started_at", "completed_at"]
    raw_id_fields = ["batch", "game"]


@admin.register(SystemMetadataJob)
class SystemMetadataJobAdmin(admin.ModelAdmin):
    list_display = [
        "status",
        "systems_processed",
        "systems_updated",
        "created_at",
        "completed_at",
    ]
    list_filter = ["status"]
    readonly_fields = ["task_id", "created_at", "started_at", "completed_at"]


@admin.register(HasheousCache)
class HasheousCacheAdmin(admin.ModelAdmin):
    list_display = [
        "hash_type",
        "hash_value_short",
        "matched",
        "game_name",
        "source",
        "created_at",
    ]
    list_filter = ["hash_type", "matched", "source"]
    search_fields = ["hash_value", "game_name", "raw_name"]
    readonly_fields = ["created_at"]

    @admin.display(description="Hash")
    def hash_value_short(self, obj):
        return (
            f"{obj.hash_value[:12]}..." if len(obj.hash_value) > 12 else obj.hash_value
        )


@admin.register(ScreenScraperLookupCache)
class ScreenScraperLookupCacheAdmin(admin.ModelAdmin):
    list_display = [
        "lookup_type",
        "lookup_value_short",
        "system_id",
        "matched",
        "screenscraper_id",
        "game_name",
        "confidence",
        "created_at",
    ]
    list_filter = ["lookup_type", "matched", "system_id"]
    search_fields = ["lookup_value", "game_name"]
    readonly_fields = ["created_at"]

    @admin.display(description="Lookup Value")
    def lookup_value_short(self, obj):
        return (
            f"{obj.lookup_value[:24]}..."
            if len(obj.lookup_value) > 24
            else obj.lookup_value
        )
