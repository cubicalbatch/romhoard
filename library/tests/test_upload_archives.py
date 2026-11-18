"""Uploaded .zip/.7z archives import each ROM member through process_upload_job."""

import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from library import tasks
from library.archive import compute_file_crc32
from library.lookup.hasheous import HasheousLookupService
from library.models import ROM, Game, Setting, UploadJob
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
    assert stored_roms() == {"Alpha (USA).zip": ("genesis", str(stored))}
    assert stored.read_bytes() == archive_bytes
    assert ROM.objects.get().crc32 == member_crc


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
