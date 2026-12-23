"""User-visible ROM diagnosis and privacy guarantees."""

import json
from io import StringIO
from zipfile import ZipFile

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from library.models import Game, ROM, ROMSet, ScanJob, ScanPath, Setting, System
from library.scanner import scan_directory
from library.system_loader import sync_systems


@pytest.mark.django_db
def test_diagnose_roms_explains_missing_and_wrong_systems_without_leaking_names(
    tmp_path,
):
    sync_systems()
    root = tmp_path / "private-user" / "roms"
    (root / "XBOX360").mkdir(parents=True)
    (root / "PSP").mkdir()
    (root / "unrecognized-private-folder").mkdir()
    (root / "NeoGeo").mkdir()
    xbox_file = root / "XBOX360" / "private-title.iso"
    xbox_file.write_bytes(b"private-content")
    (root / "PSP" / "missing-title.iso").write_bytes(b"psp")
    (root / "PSP" / "second-title.iso").write_bytes(b"psp")
    (root / "unrecognized-private-folder" / "lost-title.iso").write_bytes(b"unknown")
    (root / "unrecognized-private-folder" / "secret.private-extension").write_bytes(
        b"x"
    )
    with ZipFile(root / "NeoGeo" / "private-arcade.zip", "w") as zf:
        zf.writestr("private-arcade.bin", b"rom")

    ScanPath.objects.create(path=str(root))
    ScanJob.objects.create(
        path=str(root),
        task_id="private-task",
        errors=["private-password at /private/root"],
    )
    Setting.objects.create(key="screenscraper_username", value="private-credential")
    game = Game.objects.create(
        name="private-game",
        system=System.objects.get(slug="psp"),
        name_source="private-source",
    )
    ROM.objects.create(
        rom_set=ROMSet.objects.create(game=game),
        file_path=str(xbox_file),
        file_name=xbox_file.name,
        file_size=xbox_file.stat().st_size,
        crc32="deadbeef",
    )

    out = StringIO()
    call_command("diagnose_roms", stdout=out)
    raw = out.getvalue()
    report = json.loads(raw)
    files = report["scan_paths"][0]["files"]
    assert report["scan_paths"][0]["last_scan"]["error_count"] == 1
    assert any(
        f["reason"] == "folder"
        and f["predicted_system"] == "xbox360"
        and f.get("stored_system") == ["psp"]
        and f["system_mismatch"]
        for f in files
    )
    assert any(
        f["extension"] == ".iso"
        and f["reason"] == "no_folder_match"
        and f["status"] == "skipped"
        for f in files
    )
    assert any(
        f["predicted_system"] == "psp"
        and f["status"] == "not_imported"
        and f["count"] == 2
        for f in files
    )
    assert any(
        f["reason"] == "archive_as_rom" and f["predicted_system"] == "neogeo"
        for f in files
    )
    assert any(
        f["extension"] == "other" and f["reason"] == "no_folder_match" for f in files
    )
    assert all(
        secret not in raw
        for secret in (
            "private-user",
            "private-title",
            "private-game",
            "unrecognized-private-folder",
            "private-password",
            "private-credential",
            "deadbeef",
            "private-content",
            "private-extension",
            "private-source",
        )
    )

    out = StringIO()
    call_command("diagnose_roms", "--details", stdout=out, stderr=StringIO())
    detailed = out.getvalue()
    assert "XBOX360/private-title.iso" in detailed
    assert "deadbeef" in detailed
    assert "private-game" in detailed
    assert str(tmp_path) not in detailed
    assert "private-password" not in detailed


@pytest.mark.django_db
def test_diagnose_roms_archive_members_and_missing_records(tmp_path):
    sync_systems()
    root = tmp_path / "roms"
    (root / "PSP").mkdir(parents=True)
    with ZipFile(root / "PSP" / "bundle.zip", "w") as zf:
        zf.writestr("one.iso", b"one")
        zf.writestr("two.iso", b"two")
        zf.writestr("nested.zip", b"nested")
    psp = System.objects.get(slug="psp")
    game = Game.objects.create(name="Old", system=psp)
    ROM.objects.create(
        rom_set=ROMSet.objects.create(game=game),
        file_path=str(root / "PSP" / "gone.iso"),
        file_name="gone.iso",
        file_size=1,
    )
    out = StringIO()
    call_command("diagnose_roms", str(root), stdout=out)
    rows = json.loads(out.getvalue())["scan_paths"][0]["files"]
    assert (
        sum(
            row["count"]
            for row in rows
            if row["kind"] == "member" and row["predicted_system"] == "psp"
        )
        == 2
    )
    assert any(row["reason"] == "nested_archive" for row in rows)
    assert any(
        row["reason"] == "missing_on_disk" and row["stored_system"] == ["psp"]
        for row in rows
    )
    assert any(
        row["status"] == "not_imported" and row["kind"] == "member" for row in rows
    )


@pytest.mark.django_db
def test_diagnose_roms_exposes_ancestor_precedence_and_redacts_custom_alias(tmp_path):
    sync_systems()
    root = tmp_path / "XBOX360" / "roms"
    root.mkdir(parents=True)
    (root / "game.iso").write_bytes(b"rom")
    (root / "PSP").mkdir()
    (root / "PSP" / "game.iso").write_bytes(b"rom")
    out = StringIO()
    call_command("diagnose_roms", str(root), stdout=out)
    rows = json.loads(out.getvalue())["scan_paths"][0]["files"]
    # The scan-root ancestor alias classifies files with no nearer folder.
    ancestor = next(
        row for row in rows if row["folder_scope"] == "ancestor_of_scan_root"
    )
    assert ancestor["predicted_system"] == "xbox360"
    assert ancestor["folder_alias"] == "XBOX360"
    # A nearer folder inside the scan root wins over the ancestor alias.
    nested = next(row for row in rows if row["folder_scope"] == "within_scan_root")
    assert nested["predicted_system"] == "psp"
    assert nested["folder_alias"] == "PSP"

    psp = System.objects.get(slug="psp")
    psp.folder_names = ["private-custom-alias"]
    psp.save(update_fields=["folder_names"])
    (root / "private-custom-alias").mkdir()
    (root / "private-custom-alias" / "game.cso").write_bytes(b"rom")
    out = StringIO()
    call_command("diagnose_roms", str(root), stdout=out)
    raw = out.getvalue()
    assert "private-custom-alias" not in raw
    report = json.loads(raw)
    assert {"system": "psp", "fields": ["folder_names"]} in report["config_drift"]
    assert any(
        row["folder_alias"] == "custom_alias"
        for row in report["scan_paths"][0]["files"]
    )

    psp.delete()
    out = StringIO()
    call_command("diagnose_roms", str(root), stdout=out)
    assert {"system": "psp", "fields": ["missing_from_database"]} in json.loads(
        out.getvalue()
    )["config_drift"]


@pytest.mark.django_db
def test_diagnose_roms_flags_archive_as_rom_zip_without_game_data(tmp_path):
    sync_systems()
    root = tmp_path / "roms"
    (root / "SNK - Neo Geo" / "Kawaks").mkdir(parents=True)
    with ZipFile(root / "SNK - Neo Geo" / "Kawaks" / "inis.zip", "w") as zf:
        zf.writestr("WinKawaks.ini", b"[cfg]")
    with ZipFile(root / "SNK - Neo Geo" / "garou.zip", "w") as zf:
        zf.writestr("253d-p1.rom", b"rom")
    ScanPath.objects.create(path=str(root))

    out = StringIO()
    call_command("diagnose_roms", "--details", stdout=out, stderr=StringIO())
    files = {
        f["relative_path"]: f for f in json.loads(out.getvalue())["scan_paths"][0]["files"]
    }

    junk = files["SNK - Neo Geo/Kawaks/inis.zip"]
    assert junk["reason"] == "no_game_content"
    assert junk["predicted_system"] is None
    assert files["SNK - Neo Geo/garou.zip"]["predicted_system"] == "neogeo"


@pytest.fixture
def mixed_library(tmp_path):
    """A library covering the scanner's detection and archive rules."""
    sync_systems()
    root = tmp_path / "roms"

    def add(path: str, *members: str, data: bytes = b"rom") -> None:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not members:
            target.write_bytes(data)
            return
        with ZipFile(target, "w") as archive:
            for index, member in enumerate(members):
                archive.writestr(member, b"rom%d" % index)

    add("GBA/Loose (USA).gba")
    add("GBA/gba_bios.bin")
    add("GBA/BioShock Advance (USA).gba")
    add("bios/Looks Like A Game.gba")
    add("GBA/notes.txt")
    add("unsorted/Sonic.md", data=b"# Notes about Sonic")
    add("unsorted/Streets.md", data=b"SEGA\0\0rom")
    # One game next to the BIOS it needs: the BIOS is never the import.
    add("GBA/Boot Pack.zip", "[BIOS] Boot.gba", "bios/boot.gba", "Game (USA).gba")
    # Same title for two systems, and two regions of one title.
    add("unsorted/Both.zip", "Tetris.gba", "Tetris.nes")
    add("GBA/Regions.zip", "Game Two (USA).gba", "Game Two (Japan).gba")
    # One game in several discs stays a single import.
    add("PSP/Discs.zip", "Saga (USA) (Disc 1).iso", "Saga (USA) (Disc 2).iso")
    add("PS1/Wild Arms (USA).zip", "Wild Arms (USA).cue", "Wild Arms.bin")
    # A GoodMerge pack imports one preferred dump per release.
    add(
        "NES/Contra.zip",
        "Contra (J).nes",
        "Contra (U) [b1].nes",
        "Contra (U) [!].nes",
        "Contra (U) [h1].nes",
    )
    # Tags that mention a BIOS describe a game.
    add("Satellaview/BS Zelda [req BS-X bios].zip", "BS Zelda (Japan).bs")
    add("NeoGeo/garou.zip", "253d-p1.rom", "253d-c1.rom")
    add("NeoGeo/config.zip", "WinKawaks.ini")
    return root


def diagnose(root) -> list[dict]:
    """Return the detailed report rows for a directory."""
    out = StringIO()
    call_command("diagnose_roms", "--details", str(root), stdout=out, stderr=StringIO())
    return json.loads(out.getvalue())["scan_paths"][0]["files"]


@pytest.mark.django_db
def test_diagnose_roms_predicts_exactly_what_the_scanner_imports(mixed_library):
    """The report explains scans only while both apply the same rules."""
    predicted = {
        (row["relative_path"], row["predicted_system"])
        for row in diagnose(mixed_library)
        if row["status"] == "not_imported"
    }

    result = scan_directory(str(mixed_library), fetch_metadata=False)

    assert result["errors"] == []
    imported = {
        (rom.file_path.removeprefix(f"{mixed_library}/"), rom.game.system.slug)
        for rom in ROM.objects.select_related("rom_set__game__system")
    }
    assert predicted == imported
    assert ("GBA/Boot Pack.zip!Game (USA).gba", "gba") in imported
    assert {system for path, system in imported if path.startswith("unsorted/Both")} == {
        "gba",
        "nes",
    }

    rows = diagnose(mixed_library)
    assert {row["status"] for row in rows if "stored_system" in row} == {"stored"}
    assert not any(row.get("system_mismatch") for row in rows)
    assert not any(row["status"] == "not_imported" for row in rows)


@pytest.mark.django_db
def test_diagnose_roms_reports_bios_members(mixed_library):
    """BIOS files inside archives are named as the reason, as on disk."""
    rows = {row["relative_path"]: row for row in diagnose(mixed_library)}
    for member in ("[BIOS] Boot.gba", "bios/boot.gba"):
        row = rows[f"GBA/Boot Pack.zip!{member}"]
        assert (row["reason"], row["predicted_system"]) == ("bios", None)
        assert row["status"] == "skipped"


@pytest.mark.django_db
def test_diagnose_roms_reports_skipped_dumps_as_collapsed(mixed_library):
    """A dump left out for a better one is reported, never silently lost."""
    rows = {row["relative_path"]: row for row in diagnose(mixed_library)}
    statuses = {
        member: rows[f"NES/Contra.zip!{member}"]["status"]
        for member in (
            "Contra (J).nes",
            "Contra (U) [b1].nes",
            "Contra (U) [!].nes",
            "Contra (U) [h1].nes",
        )
    }
    assert statuses == {
        "Contra (J).nes": "not_imported",
        "Contra (U) [b1].nes": "collapsed",
        "Contra (U) [!].nes": "not_imported",
        "Contra (U) [h1].nes": "collapsed",
    }
    assert rows["PS1/Wild Arms (USA).zip!Wild Arms.bin"]["status"] == "collapsed"


@pytest.mark.django_db
def test_diagnose_roms_only_reads(mixed_library):
    """Safe to run on a live library: no writes to the database or the files."""
    scan_directory(str(mixed_library), fetch_metadata=False)
    files = {
        path: (path.stat().st_mtime_ns, path.stat().st_size)
        for path in mixed_library.rglob("*")
    }

    with CaptureQueriesContext(connection) as queries:
        diagnose(mixed_library)

    assert queries.captured_queries
    for query in queries.captured_queries:
        assert query["sql"].lstrip().upper().startswith(("SELECT", "DECLARE")), query
    assert files == {
        path: (path.stat().st_mtime_ns, path.stat().st_size)
        for path in mixed_library.rglob("*")
    }
