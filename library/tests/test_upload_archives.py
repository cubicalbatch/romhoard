"""Uploads are imported the way a scan of the library would import them."""

import struct
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from procrastinate.exceptions import JobAborted

from library import tasks
from library.archive import compute_file_crc32
from library.lookup.hasheous import HasheousLookupService
from library.models import ROM, Game, Setting, System, UploadJob
from library.scanner import scan_directory
from library.system_loader import sync_systems

pytestmark = pytest.mark.django_db


@pytest.fixture
def library_root(tmp_path) -> Path:
    sync_systems()
    root = tmp_path / "library"
    Setting.objects.create(key="library_root", value=str(root))
    return root


@pytest.fixture
def upload_job(tmp_path, settings) -> UploadJob:
    settings.UPLOAD_TEMP_DIR = str(tmp_path / "uploads")
    return UploadJob.objects.create(
        status=UploadJob.STATUS_PROCESSING, fetch_metadata=False
    )


@pytest.fixture(autouse=True)
def no_followup_jobs():
    with (
        patch("library.tasks.queue_game_followup"),
        patch("library.tasks.auto_fetch_system_icons"),
    ):
        yield


def job_dir(job: UploadJob) -> Path:
    from library.upload import get_upload_job_dir

    return Path(get_upload_job_dir(job.pk))


def upload_zip(job: UploadJob, name: str, members: dict[str, bytes]) -> Path:
    """Place an uploaded zip in the job's temp dir, as upload_file does."""
    folder = job_dir(job)
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / name
    with zipfile.ZipFile(archive, "w") as zf:
        for member, data in members.items():
            zf.writestr(member, data)
    return archive


def hasheous_knows(crcs: dict[str, str]):
    """Stub Hasheous: only the given CRCs are known, as the given platforms."""

    def lookup(self, crc: str = "", **kwargs):
        platform = crcs.get(crc)
        return {"name": "Known", "platform": {"name": platform}} if platform else None

    return patch.object(HasheousLookupService, "_api_lookup", lookup)


def process(job: UploadJob) -> UploadJob:
    context = MagicMock()
    context.should_abort.return_value = False
    tasks.process_upload_job.func(context, job.pk)
    job.refresh_from_db()
    return job


def stored_roms() -> dict[str, tuple[str, str]]:
    """file_name -> (system slug, file_path) for every stored ROM."""
    return {
        rom.file_name: (rom.rom_set.game.system.slug, rom.file_path)
        for rom in ROM.objects.select_related("rom_set__game__system")
    }


def stored_files(library_root: Path) -> list[str]:
    """Paths of all files below the library root, hidden ones included."""
    return sorted(
        str(path.relative_to(library_root))
        for path in library_root.rglob("*")
        if path.is_file()
    )


def assert_rescan_changes_nothing(library_root: Path) -> None:
    before = list(ROM.objects.order_by("pk").values())
    result = scan_directory(str(library_root), fetch_metadata=False)
    assert (result["added"], result["deleted_roms"], result["errors"]) == (0, 0, [])
    assert list(ROM.objects.order_by("pk").values()) == before


def chd_bytes(sha1: str) -> bytes:
    """A minimal CHD v5 header carrying the disc's internal SHA1."""
    header = bytearray(124)
    header[0:8] = b"MComprHD"
    header[8:16] = struct.pack(">II", 124, 5)
    header[84:104] = bytes.fromhex(sha1)
    return bytes(header)


def upload_loose(job: UploadJob, name: str, data: bytes) -> Path:
    folder = job_dir(job)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def test_multi_game_zip_imports_every_game(library_root, upload_job):
    members = {
        "Alpha (USA).gba": b"alpha rom",
        "Beta (USA).gba": b"beta rom",
        "Gamma (Europe).gba": b"gamma rom",
    }
    upload_zip(upload_job, "Pack.zip", members)

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED, job.errors
    assert (job.games_added, job.games_failed, job.errors) == (3, 0, [])
    gba = library_root / "gba"
    assert stored_roms() == {name: ("gba", str(gba / name)) for name in members}
    for name, data in members.items():
        assert (gba / name).read_bytes() == data
    assert sorted(Game.objects.values_list("name", flat=True)) == [
        "Alpha",
        "Beta",
        "Gamma",
    ]
    assert not job_dir(job).exists()


def test_zip_with_games_for_two_systems_imports_each_under_its_system(
    library_root, upload_job
):
    upload_zip(
        upload_job,
        "Mixed.zip",
        {"Alpha (USA).gba": b"gba rom", "Mario (USA).nes": b"nes rom"},
    )

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED, job.errors
    assert (job.games_added, job.errors) == (2, [])
    assert stored_roms() == {
        "Alpha (USA).gba": ("gba", str(library_root / "gba" / "Alpha (USA).gba")),
        "Mario (USA).nes": ("nes", str(library_root / "nes" / "Mario (USA).nes")),
    }


def test_archive_identified_as_a_whole_imports_every_game(library_root, upload_job):
    """Members with no exclusive extension take the system Hasheous gives the
    whole archive; a multi-game archive is split into one ROM per game."""
    members = {"Alpha (USA).bin": b"alpha rom", "Beta (USA).bin": b"beta rom"}
    archive = upload_zip(upload_job, "Pack.zip", members)

    with hasheous_knows({compute_file_crc32(str(archive)): "Sega Mega Drive"}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED, job.errors
    assert (job.games_added, job.games_failed, job.errors) == (2, 0, [])
    genesis = library_root / "genesis"
    assert stored_roms() == {name: ("genesis", str(genesis / name)) for name in members}
    for name, data in members.items():
        assert (genesis / name).read_bytes() == data


def test_single_game_archive_identified_as_a_whole_stays_intact(
    library_root, upload_job
):
    archive = upload_zip(upload_job, "Alpha (USA).zip", {"Alpha (USA).bin": b"rom"})
    archive_bytes = archive.read_bytes()
    with zipfile.ZipFile(archive) as zf:
        member_crc = format(zf.getinfo("Alpha (USA).bin").CRC, "08x")

    with hasheous_knows({compute_file_crc32(str(archive)): "Sega Mega Drive"}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED, job.errors
    assert (job.games_added, job.errors) == (1, [])
    stored = library_root / "genesis" / "Alpha (USA).zip"
    assert stored.read_bytes() == archive_bytes
    rom = ROM.objects.get()
    assert (rom.file_name, rom.crc32) == ("Alpha (USA).zip", member_crc)
    # Stored as an archived ROM, so downloads extract it and rescans keep it.
    assert rom.file_path == f"{stored}!Alpha (USA).bin"
    assert (rom.archive_path, rom.path_in_archive) == (str(stored), "Alpha (USA).bin")
    assert rom.file_size == len(b"rom")
    assert_rescan_changes_nothing(library_root)


def test_unidentified_member_awaits_a_system_choice(client, library_root, upload_job):
    """An identified sibling does not make the archive's other ROMs vanish:
    they wait for the user's system choice like an unidentified upload."""
    upload_zip(
        upload_job,
        "Pack.zip",
        {
            "Alpha (USA).gba": b"gba rom",
            "Beta (Hack).bin": b"\x00beta rom",
            "readme.txt": b"not a rom",
        },
    )

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_AWAITING_INPUT, job.errors
    assert job.games_added == 1
    assert list(stored_roms()) == ["Alpha (USA).gba"]
    [pending] = job.unidentified_files
    assert pending["filename"] == "Beta (Hack).bin"
    pending_path = Path(pending["temp_path"])
    assert pending_path.parent == job_dir(job)
    assert pending_path.read_bytes() == b"\x00beta rom"
    assert not (job_dir(job) / "Pack.zip").exists()

    response = client.post(
        f"/upload/{job.pk}/resolve/",
        {"assignments": {pending["temp_path"]: "genesis"}},
        content_type="application/json",
    )

    assert response.status_code == 200
    job.refresh_from_db()
    assert job.status == UploadJob.STATUS_COMPLETED
    beta = library_root / "genesis" / "Beta (Hack).bin"
    assert stored_roms()["Beta (Hack).bin"] == ("genesis", str(beta))
    assert beta.read_bytes() == b"\x00beta rom"
    assert not job_dir(job).exists()


def test_archive_without_identified_members_awaits_intact(library_root, upload_job):
    """With nothing identified, the archive itself waits for a system choice
    (an arcade set is one game, not a pile of unknown chip files)."""
    archive = upload_zip(
        upload_job, "pacman.zip", {"pacman.6e": b"chip", "pacman.6f": b"chip"}
    )

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_AWAITING_INPUT
    assert job.unidentified_files == [
        {"temp_path": str(archive), "filename": "pacman.zip"}
    ]
    assert archive.exists()
    assert not ROM.objects.exists()


def test_member_import_error_is_recorded_on_the_job(library_root, upload_job):
    from library.scanner import get_or_create_rom_set

    def fail_for_beta(name, *args, **kwargs):
        if name == "Beta":
            raise RuntimeError("database unavailable")
        return get_or_create_rom_set(name, *args, **kwargs)

    upload_zip(
        upload_job,
        "Pack.zip",
        {"Alpha (USA).gba": b"alpha rom", "Beta (USA).gba": b"beta rom"},
    )

    with (
        hasheous_knows({}),
        patch("library.scanner.get_or_create_rom_set", side_effect=fail_for_beta),
    ):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED
    assert (job.games_added, job.games_failed) == (1, 1)
    [error] = job.errors
    assert "Beta (USA).gba" in error
    assert "database unavailable" in error


DISC_SHA1 = "5e9463fa3c0181d4fc7cf3354c50893ab6ad37d2"
SWITCH_UPDATE = "Big Game [0100000000010800][v65536].nsp"


def test_disc_image_inside_archive_is_identified_by_its_internal_sha1(
    library_root, upload_job
):
    upload_zip(
        upload_job,
        "Pack.zip",
        {"Alpha (USA).gba": b"gba", "Disc (USA).chd": chd_bytes(DISC_SHA1)},
    )

    with patch(
        "library.upload.identify_system_by_hash",
        return_value=System.objects.get(slug="ps1"),
    ):
        job = process(upload_job)

    assert job.errors == []
    disc = ROM.objects.get(file_name="Disc (USA).chd")
    assert (disc.sha1, disc.crc32) == (DISC_SHA1, "")


@pytest.mark.parametrize("archived", [False, True])
def test_switch_upload_stores_title_id_and_content_type(
    library_root, upload_job, archived
):
    if archived:
        upload_zip(upload_job, "Switch.zip", {SWITCH_UPDATE: b"nsp"})
    else:
        upload_loose(upload_job, SWITCH_UPDATE, b"nsp")

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.errors == []
    rom = ROM.objects.get()
    assert (rom.switch_title_id, rom.content_type) == ("0100000000010800", "update")


def test_markdown_upload_is_not_a_genesis_rom(library_root, upload_job):
    upload_loose(upload_job, "README.md", b"# Just some notes\n")
    upload_loose(upload_job, "Sonic (USA).md", b"\x00SEGA rom")

    with hasheous_knows({}):
        job = process(upload_job)

    assert list(stored_roms()) == ["Sonic (USA).md"]
    assert [item["filename"] for item in job.unidentified_files] == ["README.md"]


def test_document_files_inside_archive_are_not_rom_candidates(library_root, upload_job):
    upload_zip(
        upload_job,
        "Homebrew.zip",
        {"Game.gba": b"gba rom", "README": b"read me", "src/Makefile": b"all:"},
    )

    with hasheous_knows({}):
        job = process(upload_job)

    assert (job.status, job.unidentified_files) == (UploadJob.STATUS_COMPLETED, [])
    # One game: the archive stays intact, as a scan stores it
    rom = ROM.objects.get()
    assert (rom.file_name, rom.path_in_archive) == ("Homebrew.zip", "Game.gba")


@pytest.mark.parametrize("identified_by", ["archive", "chips"])
def test_arcade_set_is_imported_as_one_game(library_root, upload_job, identified_by):
    archive = upload_zip(
        upload_job, "pacman.zip", {"pacman.6e": b"chip e", "pacman.6f": b"chip f"}
    )
    if identified_by == "archive":
        known = {compute_file_crc32(str(archive)): "Arcade"}
    else:
        with zipfile.ZipFile(archive) as zf:
            known = {format(info.CRC, "08x"): "Arcade" for info in zf.infolist()}

    with hasheous_knows(known):
        job = process(upload_job)

    assert (job.status, job.errors, job.games_added) == (
        UploadJob.STATUS_COMPLETED,
        [],
        1,
    )
    stored = library_root / "arcade" / "pacman.zip"
    assert stored_roms() == {"pacman.zip": ("arcade", str(stored))}
    assert stored_files(library_root) == ["arcade/pacman.zip"]
    assert ROM.objects.get().archive_path == ""
    assert_rescan_changes_nothing(library_root)


def test_member_with_a_very_long_name_is_imported(library_root, upload_job):
    name = "A" * 246 + ".gba"
    upload_zip(upload_job, "Pack.zip", {name: b"gba rom", "Other.gba": b"gba rom 2"})

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.errors == []
    assert sorted(stored_roms()) == [name, "Other.gba"]


def test_cancel_stops_between_archive_members(library_root, upload_job):
    upload_zip(
        upload_job,
        "Pack.zip",
        {f"Game {letter} (USA).gba": letter.encode() for letter in "ABCD"},
    )
    context = MagicMock()
    context.should_abort.side_effect = lambda: ROM.objects.exists()

    with hasheous_knows({}), pytest.raises(JobAborted):
        tasks.process_upload_job.func(context, upload_job.pk)

    upload_job.refresh_from_db()
    assert upload_job.status == UploadJob.STATUS_CANCELLED
    assert upload_job.completed_at is not None
    assert upload_job.games_added == 1
    assert ROM.objects.count() == 1
    assert not job_dir(upload_job).exists()


def test_upload_awaiting_a_system_choice_is_not_completed(library_root, upload_job):
    upload_loose(upload_job, "mystery.bin", b"\x00")

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_AWAITING_INPUT
    assert job.completed_at is None


def test_failed_import_leaves_no_file_in_the_library(library_root, upload_job):
    upload_loose(upload_job, "Alpha (USA).gba", b"rom")

    with (
        hasheous_knows({}),
        patch("library.models.ROM.objects.create", side_effect=RuntimeError("no db")),
    ):
        job = process(upload_job)

    assert (job.games_failed, job.games_added) == (1, 0)
    assert "no db" in job.errors[0]
    assert stored_files(library_root) == []
    assert not Game.objects.exists()


def test_failed_followup_is_not_left_half_imported(library_root, upload_job):
    """Follow-up jobs are published with the ROM's records or not at all."""
    upload_loose(upload_job, "Alpha (USA).gba", b"rom")

    with (
        hasheous_knows({}),
        patch("library.tasks.queue_game_followup", side_effect=RuntimeError("queue")),
    ):
        job = process(upload_job)

    assert job.games_failed == 1
    assert stored_files(library_root) == []
    assert not ROM.objects.exists()


# A GoodMerge pack: two releases, and bad/hacked/trained copies of one
GOODMERGE_PACK = {
    "Contra (J).nes": b"\x00contra japan",
    "Contra (U) [!].nes": b"\x00contra usa",
    "Contra (U) [b1].nes": b"\x00contra bad dump",
    "Contra (U) [h1].nes": b"\x00contra hack",
    "Contra (U) [t1].nes": b"\x00contra trainer",
}


def rom_rows() -> list[tuple]:
    """What every stored ROM is, wherever its file lives."""
    return sorted(
        (
            rom.rom_set.game.system.slug,
            rom.rom_set.game.name,
            rom.rom_set.region,
            rom.rom_set.revision,
            rom.file_name,
            rom.file_size,
            rom.crc32,
            tuple(rom.tags),
        )
        for rom in ROM.objects.select_related("rom_set__game__system")
    )


def scanned_rom_rows(
    tmp_path: Path, folder: str, name: str, members: dict[str, bytes]
) -> list[tuple]:
    """Rows a scan stores for the archive in the folder; deleted again after."""
    archive = tmp_path / "scanned" / folder / name
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w") as zf:
        for member, data in members.items():
            zf.writestr(member, data)
    with patch("library.tasks.queue_game_followup", return_value=(False, False)):
        result = scan_directory(str(archive.parent), fetch_metadata=False)
    assert result["errors"] == []
    rows = rom_rows()
    Game.objects.all().delete()
    return rows


@pytest.mark.parametrize(
    ("folder", "name", "members", "expected_files"),
    [
        (
            "nes",
            "Contra.zip",
            GOODMERGE_PACK,
            ["nes/Contra (J).nes", "nes/Contra (U) [!].nes"],
        ),
        (
            "unsorted",
            "Mixed.zip",
            {
                "Contra (U) [!].nes": b"\x00contra usa",
                "Contra (U) [b1].nes": b"\x00contra bad dump",
                "Alpha (USA).gba": b"\x00alpha",
            },
            ["gba/Alpha (USA).gba", "nes/Contra (U) [!].nes"],
        ),
    ],
)
def test_goodmerge_pack_upload_stores_what_a_scan_stores(
    tmp_path, library_root, upload_job, folder, name, members, expected_files
):
    """Only the preferred dump of each release is imported, as by a scan."""
    scanned = scanned_rom_rows(tmp_path, folder, name, members)
    upload_zip(upload_job, name, members)

    with hasheous_knows({}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED, job.errors
    assert (job.games_failed, job.errors) == (0, [])
    assert rom_rows() == scanned
    assert stored_files(library_root) == expected_files
    assert_rescan_changes_nothing(library_root)


def test_disc_archive_upload_stays_whole_like_a_scan(
    tmp_path, library_root, upload_job
):
    """Hasheous knowing the disc image is enough: its sheet is part of the
    same game, so the archive is stored whole with one ROM, as a scan does."""
    members = {
        "Wild Arms (USA).cue": b'FILE "Wild Arms (USA).bin" BINARY\n',
        "Wild Arms (USA).bin": b"\x00disc image",
    }
    scanned = scanned_rom_rows(tmp_path, "ps1", "Wild Arms (USA).zip", members)
    archive = upload_zip(upload_job, "Wild Arms (USA).zip", members)
    with zipfile.ZipFile(archive) as zf:
        disc_crc = format(zf.getinfo("Wild Arms (USA).bin").CRC, "08x")

    with hasheous_knows({disc_crc: "Sony PlayStation"}):
        job = process(upload_job)

    assert job.status == UploadJob.STATUS_COMPLETED, job.errors
    assert job.unidentified_files == []
    assert rom_rows() == scanned
    assert stored_files(library_root) == ["ps1/Wild Arms (USA).zip"]
    assert_rescan_changes_nothing(library_root)


class TestImportResolvedUploadFile:
    """import_resolved_upload_file imports one file under a user-chosen system."""

    def resolve(self, job: UploadJob, path: Path, slug: str) -> dict:
        from library.upload import import_resolved_upload_file

        before = UploadJob.objects.filter(pk=job.pk).values().get()
        result = import_resolved_upload_file(
            job, str(path), path.name, System.objects.get(slug=slug)
        )
        assert UploadJob.objects.filter(pk=job.pk).values().get() == before
        assert (job.games_added, job.games_skipped, job.games_failed) == (0, 0, 0)
        return result

    def test_loose_file(self, library_root, upload_job):
        path = upload_loose(upload_job, "Alpha (USA).bin", b"\x00rom")

        result = self.resolve(upload_job, path, "genesis")

        assert result == {"success": True, "added": 1, "skipped": 0}
        rom = ROM.objects.get()
        assert rom.file_path == str(library_root / "genesis" / "Alpha (USA).bin")
        assert rom.crc32 == compute_file_crc32(rom.file_path)
        assert rom.rom_set.game.default_rom_set_id == rom.rom_set_id
        assert not path.exists()
        tasks.queue_game_followup.assert_called_once_with(
            rom.rom_set.game, use_hasheous=True, fetch_metadata=False
        )
        assert_rescan_changes_nothing(library_root)

    def test_duplicate_is_skipped(self, library_root, upload_job):
        self.resolve(
            upload_job, upload_loose(upload_job, "Alpha.bin", b"\x00rom"), "genesis"
        )
        again = upload_loose(upload_job, "Alpha.bin", b"\x00rom")

        result = self.resolve(upload_job, again, "genesis")

        assert result == {"success": True, "added": 0, "skipped": 1}
        assert ROM.objects.count() == 1
        assert not again.exists()

    def test_chd_stores_internal_sha1(self, library_root, upload_job):
        path = upload_loose(upload_job, "Disc (USA).chd", chd_bytes(DISC_SHA1))

        assert self.resolve(upload_job, path, "ps1")["added"] == 1

        rom = ROM.objects.get()
        assert (rom.sha1, rom.crc32) == (DISC_SHA1, "")

    def test_switch_file_is_classified_and_not_hashed(self, library_root, upload_job):
        path = upload_loose(upload_job, SWITCH_UPDATE, b"nsp")

        assert self.resolve(upload_job, path, "switch")["added"] == 1

        rom = ROM.objects.get()
        assert (rom.switch_title_id, rom.content_type, rom.crc32) == (
            "0100000000010800",
            "update",
            "",
        )

    def test_arcade_archive_is_the_rom(self, library_root, upload_job):
        path = upload_zip(upload_job, "pacman.zip", {"pacman.6e": b"chip"})

        assert self.resolve(upload_job, path, "arcade")["added"] == 1

        stored = library_root / "arcade" / "pacman.zip"
        rom = ROM.objects.get()
        assert (rom.file_path, rom.archive_path) == (str(stored), "")
        assert rom.crc32 == compute_file_crc32(str(stored))
        assert_rescan_changes_nothing(library_root)

    def test_single_game_archive_stays_intact(self, library_root, upload_job):
        path = upload_zip(upload_job, "Alpha (USA).zip", {"d/Alpha (USA).bin": b"rom"})

        assert self.resolve(upload_job, path, "genesis")["added"] == 1

        rom = ROM.objects.get()
        stored = library_root / "genesis" / "Alpha (USA).zip"
        assert (rom.archive_path, rom.path_in_archive) == (
            str(stored),
            "d/Alpha (USA).bin",
        )
        assert stored_files(library_root) == ["genesis/Alpha (USA).zip"]
        assert_rescan_changes_nothing(library_root)

    def test_multi_game_archive_is_split(self, library_root, upload_job):
        path = upload_zip(
            upload_job,
            "Pack.zip",
            {
                "Alpha (USA).bin": b"\x00a",
                "Beta (USA).bin": b"\x00b",
                "README.md": b"# Not a Genesis ROM\n",
            },
        )

        result = self.resolve(upload_job, path, "genesis")

        assert result == {"success": True, "added": 2, "skipped": 0}
        assert stored_files(library_root) == [
            "genesis/Alpha (USA).bin",
            "genesis/Beta (USA).bin",
        ]
        assert not path.exists()
        assert_rescan_changes_nothing(library_root)

    def test_goodmerge_pack_stores_what_a_scan_stores(
        self, tmp_path, library_root, upload_job
    ):
        members = {
            "Sonic (J).bin": b"\x00sonic japan",
            "Sonic (U) [!].bin": b"\x00sonic usa",
            "Sonic (U) [b1].bin": b"\x00sonic bad dump",
            "Sonic (U) [h1].bin": b"\x00sonic hack",
        }
        scanned = scanned_rom_rows(tmp_path, "genesis", "Sonic.zip", members)
        path = upload_zip(upload_job, "Sonic.zip", members)

        result = self.resolve(upload_job, path, "genesis")

        assert result == {"success": True, "added": 2, "skipped": 0}
        assert rom_rows() == scanned
        assert stored_files(library_root) == [
            "genesis/Sonic (J).bin",
            "genesis/Sonic (U) [!].bin",
        ]
        assert_rescan_changes_nothing(library_root)

    def test_disc_archive_stays_whole_like_a_scan(
        self, tmp_path, library_root, upload_job
    ):
        members = {
            "Saga (USA).m3u": b"Saga (USA) (Disc 1).cue\nSaga (USA) (Disc 2).cue\n",
            "Saga (USA) (Disc 1).cue": b'FILE "Saga (USA) (Disc 1).bin" BINARY\n',
            "Saga (USA) (Disc 1).bin": b"\x00disc one",
            "Saga (USA) (Disc 2).cue": b'FILE "Saga (USA) (Disc 2).bin" BINARY\n',
            "Saga (USA) (Disc 2).bin": b"\x00disc two",
        }
        scanned = scanned_rom_rows(tmp_path, "ps1", "Saga (USA).zip", members)
        path = upload_zip(upload_job, "Saga (USA).zip", members)

        assert self.resolve(upload_job, path, "ps1")["added"] == 1

        assert rom_rows() == scanned
        assert stored_files(library_root) == ["ps1/Saga (USA).zip"]
        assert_rescan_changes_nothing(library_root)

    @pytest.mark.parametrize(
        ("slug", "members"),
        [
            ("arcade", {"readme.txt": b"docs", "mame.ini": b"config"}),
            ("genesis", {"notes.txt": b"docs"}),
        ],
    )
    def test_archive_without_roms_is_refused(
        self, library_root, upload_job, slug, members
    ):
        path = upload_zip(upload_job, "Docs.zip", members)

        result = self.resolve(upload_job, path, slug)

        assert result["success"] is False and result["error"]
        assert not library_root.exists() or stored_files(library_root) == []
        assert not ROM.objects.exists()

    @pytest.mark.parametrize("slug", ["arcade", "genesis"])
    def test_corrupt_archive_is_an_error_not_an_exception(
        self, library_root, upload_job, slug
    ):
        path = upload_loose(upload_job, "broken.zip", b"not a zip")

        result = self.resolve(upload_job, path, slug)

        assert result["success"] is False and result["error"]
        assert not library_root.exists() or stored_files(library_root) == []

    def test_missing_temp_file_is_an_error(self, library_root, upload_job):
        result = self.resolve(upload_job, job_dir(upload_job) / "gone.bin", "genesis")

        assert result["success"] is False and result["error"]

    @pytest.mark.parametrize("name", ["Alpha.bin", "Alpha.zip", "pacman.zip"])
    def test_database_failure_leaves_no_stray_file(
        self, library_root, upload_job, name
    ):
        slug = "arcade" if name == "pacman.zip" else "genesis"
        if name.endswith(".zip"):
            path = upload_zip(upload_job, name, {"Alpha.bin": b"\x00rom"})
        else:
            path = upload_loose(upload_job, name, b"\x00rom")

        with patch(
            "library.romset_scoring.recalculate_default_romset",
            side_effect=RuntimeError("database unavailable"),
        ):
            result = self.resolve(upload_job, path, slug)

        assert result == {"success": False, "error": "database unavailable"}
        assert stored_files(library_root) == []
        assert not ROM.objects.exists() and not Game.objects.exists()

    def test_partly_failed_archive_reports_both_outcomes(
        self, library_root, upload_job
    ):
        path = upload_zip(
            upload_job, "Pack.zip", {"Alpha.bin": b"\x00a", "Beta.bin": b"\x00b"}
        )
        extract = tasks._extract_upload_member

        def fail_for_beta(archive_path, path_in_archive):
            if path_in_archive == "Beta.bin":
                raise OSError("bad CRC")
            return extract(archive_path, path_in_archive)

        with patch("library.tasks._extract_upload_member", side_effect=fail_for_beta):
            result = self.resolve(upload_job, path, "genesis")

        assert result["success"] is False
        assert (result["added"], result["skipped"]) == (1, 0)
        assert "Beta.bin: bad CRC" in result["error"]
        assert "1 of 2" in result["error"]
        assert stored_files(library_root) == ["genesis/Alpha.bin"]


class TestUploadsAreStoredWhereRescansKeepThem:
    """An upload lands in <library_root>/<slug>/, so the system must take it.

    A file stored under a system whose extensions do not include it was
    reported added, then deleted again by the next rescan.
    """

    def resolve(self, client, job: UploadJob, path: Path, slug: str):
        return client.post(
            f"/upload/{job.pk}/resolve/",
            {"assignments": {str(path): slug}},
            content_type="application/json",
        )

    def test_assigned_upload_survives_a_library_rescan(
        self, client, library_root, upload_job
    ):
        path = upload_loose(upload_job, "Mystery File.bin", b"\x00mystery rom")
        with hasheous_knows({}):
            job = process(upload_job)
        assert job.status == UploadJob.STATUS_AWAITING_INPUT

        # Only systems taking .bin files are offered
        status = client.get(f"/upload/{job.pk}/status/")
        [item] = status.context["files"]
        offered = {system.slug for system in item["systems"]}
        assert {"genesis", "ps1", "2600"} <= offered
        assert not offered & {"snes", "gba", "nes"}
        assert 'value="snes"' not in status.content.decode()

        refused = self.resolve(client, job, path, "snes")

        assert refused.status_code == 400
        assert "SNES" in refused.json()["error"]
        assert "Mystery File.bin" in refused.json()["error"]
        job.refresh_from_db()
        assert job.status == UploadJob.STATUS_AWAITING_INPUT
        assert path.exists() and not ROM.objects.exists()

        accepted = self.resolve(client, job, path, "genesis")

        assert accepted.status_code == 200, accepted.content
        result = scan_directory(str(library_root), fetch_metadata=False)
        assert (result["deleted_roms"], result["reclassified"]) == (0, 0)
        rom = ROM.objects.select_related("rom_set__game__system").get()
        assert rom.rom_set.game.system.slug == "genesis"
        assert rom.file_path == str(library_root / "genesis" / "Mystery File.bin")

    def test_file_no_system_takes_can_only_be_skipped(
        self, client, library_root, upload_job
    ):
        path = upload_loose(upload_job, "Notes.xyz", b"\x00data")
        with hasheous_knows({}):
            job = process(upload_job)

        status = client.get(f"/upload/{job.pk}/status/")

        [item] = status.context["files"]
        assert item["systems"] == []
        content = status.content.decode()
        assert "No system accepts .xyz files" in content
        assert self.resolve(client, job, path, "genesis").status_code == 400
        assert self.resolve(client, job, path, "skip").status_code == 200

    def test_text_markdown_is_not_offered_to_genesis(
        self, client, library_root, upload_job
    ):
        """Genesis takes .md only as a binary ROM, never as a document."""
        text = upload_loose(upload_job, "README.md", b"# Notes\n")
        with hasheous_knows({}):
            job = process(upload_job)
        [item] = client.get(f"/upload/{job.pk}/status/").context["files"]
        assert item["systems"] == []

        assert self.resolve(client, job, text, "genesis").status_code == 400

    def test_hasheous_system_that_does_not_take_the_file_awaits_a_choice(
        self, library_root, upload_job
    ):
        path = upload_loose(upload_job, "Mystery File.bin", b"\x00mystery rom")
        crc = compute_file_crc32(str(path))

        with hasheous_knows({crc: "Super Nintendo Entertainment System"}):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_AWAITING_INPUT
        assert [item["filename"] for item in job.unidentified_files] == [
            "Mystery File.bin"
        ]
        assert not ROM.objects.exists()
        assert stored_files(library_root) == []

    def test_hasheous_member_system_that_does_not_take_it_awaits_a_choice(
        self, library_root, upload_job
    ):
        archive = upload_zip(
            upload_job,
            "Pack.zip",
            {"Alpha (USA).gba": b"gba rom", "Mystery.bin": b"\x00mystery"},
        )
        with zipfile.ZipFile(archive) as zf:
            crc = format(zf.getinfo("Mystery.bin").CRC, "08x")

        with hasheous_knows({crc: "Super Nintendo Entertainment System"}):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_AWAITING_INPUT, job.errors
        assert [item["filename"] for item in job.unidentified_files] == ["Mystery.bin"]
        assert list(stored_roms()) == ["Alpha (USA).gba"]
        assert stored_files(library_root) == ["gba/Alpha (USA).gba"]
        assert_rescan_changes_nothing(library_root)


def test_split_archive_keeps_builds_named_alike_in_other_folders(
    library_root, upload_job, tmp_path, settings
):
    """Two folders holding the same file name are two builds, as a scan has it.

    Identical files under other names are no duplicates (disc games may hold
    identical tracks). Uploading the same pack again adds nothing.
    """
    members = {
        "USA/Game (USA).nes": b"\x00usa build",
        "Beta/Game (USA).nes": b"\x00different beta build",
        "Other (USA).nes": b"\x00same bytes",
        "Another (USA).nes": b"\x00same bytes",
    }
    upload_zip(upload_job, "Pack.zip", members)

    with hasheous_knows({}):
        job = process(upload_job)

    assert (job.games_added, job.games_skipped, job.errors) == (4, 0, [])
    stored = sorted((library_root / "nes").iterdir())
    assert sorted(path.read_bytes() for path in stored) == sorted(members.values())
    assert_rescan_changes_nothing(library_root)

    again = UploadJob.objects.create(
        status=UploadJob.STATUS_PROCESSING, fetch_metadata=False
    )
    upload_zip(again, "Pack.zip", members)
    with hasheous_knows({}):
        again = process(again)

    assert (again.games_added, again.games_skipped, again.errors) == (0, 4, [])
    assert sorted((library_root / "nes").iterdir()) == stored


class TestBiosFilesAreNotImported:
    """A scan skips BIOS files (is_bios_file), so an uploaded one was reported
    added and then deleted by the next rescan. Uploads skip them, counted as
    skipped with a message naming the file, and never ask for their system."""

    def skipped(self, *names: str) -> list[str]:
        return [f"{name}: BIOS files are not imported" for name in names]

    def test_loose_bios_files_are_skipped(self, library_root, upload_job):
        upload_loose(upload_job, "Alpha (USA).gba", b"\x00alpha")
        upload_loose(upload_job, "[BIOS] Game Boy Advance (World).gba", b"\x00gba")
        # Hasheous knows it, and Genesis takes .bin files
        bios = upload_loose(upload_job, "md_bios.bin", b"\x00tmss")
        unknown = upload_loose(upload_job, "gba_bios.bin", b"\x00unknown")
        known = {compute_file_crc32(str(bios)): "Sega Mega Drive"}

        with hasheous_knows(known):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_COMPLETED, job.errors
        assert (job.games_added, job.games_skipped, job.games_failed) == (1, 3, 0)
        assert job.errors == self.skipped(
            "[BIOS] Game Boy Advance (World).gba", "gba_bios.bin", "md_bios.bin"
        )
        assert job.unidentified_files == []
        assert stored_files(library_root) == ["gba/Alpha (USA).gba"]
        assert not unknown.exists() and not job_dir(job).exists()
        assert_rescan_changes_nothing(library_root)

    def test_archive_named_as_a_bios_is_skipped(self, library_root, upload_job):
        upload_loose(upload_job, "Alpha (USA).gba", b"\x00alpha")
        archive = upload_zip(
            upload_job, "[BIOS] Mega-CD (USA).zip", {"us_scd1.bin": b"\x00bios"}
        )
        with zipfile.ZipFile(archive) as zf:
            member_crc = format(zf.getinfo("us_scd1.bin").CRC, "08x")

        with hasheous_knows({member_crc: "Sega Mega Drive"}):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_COMPLETED, job.errors
        assert (job.games_added, job.games_skipped) == (1, 1)
        assert job.errors == self.skipped("[BIOS] Mega-CD (USA).zip")
        assert stored_files(library_root) == ["gba/Alpha (USA).gba"]
        assert_rescan_changes_nothing(library_root)

    def test_bios_members_of_a_split_archive_are_skipped(
        self, library_root, upload_job
    ):
        upload_zip(
            upload_job,
            "Pack.zip",
            {
                "Alpha (USA).gba": b"\x00alpha",
                "[BIOS] Game Boy Advance (World).gba": b"\x00gba",
                "Mario (USA).nes": b"\x00mario",
                "BIOS/scph1001.bin": b"\x00ps1",
                "readme.txt": b"not a rom",
            },
        )

        with hasheous_knows({}):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_COMPLETED, job.errors
        assert (job.games_added, job.games_skipped, job.games_failed) == (2, 2, 0)
        assert job.errors == self.skipped(
            "[BIOS] Game Boy Advance (World).gba", "BIOS/scph1001.bin"
        )
        assert job.unidentified_files == []
        assert stored_files(library_root) == [
            "gba/Alpha (USA).gba",
            "nes/Mario (USA).nes",
        ]
        assert_rescan_changes_nothing(library_root)

    def test_archive_of_bios_files_only_is_skipped(self, library_root, upload_job):
        upload_zip(
            upload_job,
            "Firmware.zip",
            {"gba_bios.bin": b"\x00gba", "[BIOS] PlayStation (USA).bin": b"\x00ps1"},
        )

        with hasheous_knows({}):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_COMPLETED, job.errors
        assert (job.games_added, job.games_skipped) == (0, 2)
        assert job.errors == self.skipped(
            "gba_bios.bin", "[BIOS] PlayStation (USA).bin"
        )
        assert job.unidentified_files == []
        assert stored_files(library_root) == [] and not job_dir(job).exists()

    def test_multi_game_archive_reports_the_bios_it_leaves_out(
        self, library_root, upload_job
    ):
        upload_zip(
            upload_job,
            "Pack.zip",
            {
                "Alpha (USA).gba": b"\x00alpha",
                "Beta (USA).gba": b"\x00beta",
                "[BIOS] Game Boy Advance (World).gba": b"\x00gba",
            },
        )

        with hasheous_knows({}):
            job = process(upload_job)

        assert (job.games_added, job.games_skipped) == (2, 1)
        assert job.errors == self.skipped("[BIOS] Game Boy Advance (World).gba")
        assert stored_files(library_root) == [
            "gba/Alpha (USA).gba",
            "gba/Beta (USA).gba",
        ]
        assert_rescan_changes_nothing(library_root)

    def test_single_game_archive_keeps_its_bios_inside_like_a_scan(
        self, library_root, upload_job
    ):
        upload_zip(
            upload_job,
            "Alpha (USA).zip",
            {"Alpha (USA).gba": b"\x00alpha", "gba_bios.bin": b"\x00gba"},
        )

        with hasheous_knows({}):
            job = process(upload_job)

        assert job.status == UploadJob.STATUS_COMPLETED, job.errors
        assert (job.games_added, job.games_skipped, job.errors) == (1, 0, [])
        rom = ROM.objects.get()
        assert (rom.file_name, rom.path_in_archive) == (
            "Alpha (USA).zip",
            "Alpha (USA).gba",
        )
        assert_rescan_changes_nothing(library_root)

    def test_user_assigned_archive_reports_the_bios_it_leaves_out(
        self, library_root, upload_job
    ):
        from library.upload import import_resolved_upload_file

        path = upload_zip(
            upload_job,
            "Pack.zip",
            {
                "Alpha (USA).bin": b"\x00a",
                "Beta (USA).bin": b"\x00b",
                "md_bios.bin": b"\x00tmss",
            },
        )

        result = import_resolved_upload_file(
            upload_job, str(path), path.name, System.objects.get(slug="genesis")
        )

        assert result == {
            "success": True,
            "added": 2,
            "skipped": 1,
            "warning": self.skipped("md_bios.bin")[0],
        }
        assert stored_files(library_root) == [
            "genesis/Alpha (USA).bin",
            "genesis/Beta (USA).bin",
        ]
        assert_rescan_changes_nothing(library_root)
