"""Synthetic TPB maps, covers, local jobs and reader lifecycle."""

import io
import json
import os
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from pullbox.api.v1.tpb import Action, actions, boundaries, shelf
from pullbox.config import PullboxSettings
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.tpb import TPBPlan
from pullbox.services.tpb import archive, covers, ownership, publication, worker
from pullbox.services.tpb.maps import Book, Draft, Preferences, build_key, edition_key, put, state

REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
ISBN = "9780306406157"


def image(n, width=80):
    data = io.BytesIO()
    im = Image.new("RGB", (width, width * 3 // 2), (n, 100, 50))
    for x in range(0, width, 4):
        im.paste((255, n, 128), (x, 0, x + 2, im.height))
    im.save(data, "PNG")
    return data.getvalue()


@pytest.fixture
async def library(tmp_path, async_engine):
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    source = tmp_path / "comics"
    source.mkdir()
    reader = tmp_path / "reader"
    reader.mkdir()
    settings = PullboxSettings(
        data_dir=tmp_path / "data", library_root=source, tpb_reader_root=reader
    )
    async with factory() as db:
        db.add(LibraryRoot(id=1, name="Test", path=str(source)))
        for i in (1, 2):
            db.add(Series(id=i, title=f"Series {i}", sort_title=str(i), monitored=True))
        await db.flush()
        for i, kind in enumerate(
            (
                IssueType.ISSUE,
                IssueType.ISSUE,
                IssueType.ANNUAL,
                IssueType.SPECIAL,
                IssueType.ONE_SHOT,
            ),
            1,
        ):
            issue = Issue(
                id=i,
                series_id=1 if i < 3 else 2,
                issue_type=kind,
                issue_number=float(i if i < 3 else i - 2),
                comicvine_id=100 + i,
                status=IssueStatus.SKIPPED if i == 5 else IssueStatus.OWNED,
            )
            db.add(issue)
            await db.flush()
            path = source / f"{i}.cbz"
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("nested/10.png", image(i * 10))
                z.writestr("nested/2.png", image(i))
                z.writestr("ComicInfo.xml", "<ComicInfo/>")
            db.add(
                LibraryFile(
                    issue_id=i,
                    file_name=path.name,
                    file_path=str(path),
                    file_size=path.stat().st_size,
                    file_modified_at=datetime.now(UTC),
                    file_format=FileFormat.CBZ,
                    library_root_id=1,
                )
            )
        await put(db, "settings", Preferences(enabled=True, mode="latest").model_dump())
        await db.commit()
    return factory, settings


def book(*ids, **extra):
    return Book(
        volume=1, title="Origins", isbn=ISBN, issues=[{"comicvine_id": n} for n in ids], **extra
    )


async def save(db, settings, b, revision=0, mode=None):
    draft = Draft(books=[b], revision=revision, mode=mode)
    result = await boundaries(1, draft, None, db, settings, REQUEST)
    draft.token = result["token"]
    await boundaries(1, draft, None, db, settings, REQUEST)
    return result["books"][0]


async def test_range_preview_round_trip_and_concurrency(library):
    factory, settings = library
    async with factory() as db:
        first = await save(db, settings, book(issue_range=(1, 2)))
        assert [r["comicvine_id"] for r in first["issues"]] == [101, 102]
        assert Book.model_validate_json(json.dumps(first)).issues[1].issue_id == 2
        with pytest.raises(HTTPException, match="changed"):
            await save(db, settings, book(101))
        for b in [
            book(issue_range=(3, 1)),
            book(101, 101),
            book(999, 999),
            book(101, confidence="verified"),
            Book(volume=1, title="Conflict", issues=[{"comicvine_id": 101, "issue_id": 2}]),
        ]:
            with pytest.raises(HTTPException):
                await save(db, settings, b, 1)
        await save(db, settings, book(104, 101, 103), 1)
        assert (await db.get(TPBPlan, 1)).revision == 2


async def test_series_import_with_future_ranges_and_catalog_reconciliation(library):
    factory, settings = library
    async with factory() as db:
        draft = Draft(
            books=[
                book(issue_range=(1, 2)),
                Book(volume=2, title="Future", issue_range=(3, 4)),
                Book(volume=3, title="Special", issues=[{"comicvine_id": 999}]),
            ]
        )
        preview = await boundaries(1, draft, None, db, settings, REQUEST)
        assert len(preview["books"]) == 3
        assert preview["books"][1]["issues"][0]["issue_id"] is None
        draft.token = preview["token"]
        await boundaries(1, draft, None, db, settings, REQUEST)
        data = await shelf(1, None, db)
        assert data["details"][1]["eligible"]
        assert not data["details"][2]["eligible"]
        assert "not yet catalogued" in data["details"][2]["blockers"][0]
        assert not data["details"][3]["eligible"]
        with pytest.raises(HTTPException, match="not yet catalogued"):
            await actions(1, Action(action="assemble", revision=1, volume=2), None, db, REQUEST)
        db.add(
            Issue(
                id=6, series_id=1, issue_type=IssueType.ISSUE,
                issue_number=3.0, comicvine_id=106, status=IssueStatus.WANTED,
            )
        )
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        data = await shelf(1, None, db)
        assert data["revision"] == 2
        assert data["books"][1]["issues"][0]["issue_id"] == 6
        assert data["books"][1]["issues"][1]["issue_id"] is None
        assert not data["details"][2]["eligible"]
        assert any("not owned" in r for r in data["details"][2]["blockers"])
        assert data["books"][0] == preview["books"][0]


async def test_publish_rebuild_recover_and_modes(library):
    factory, settings = library
    root = settings.tpb_reader_root / "live"
    originals = {p: p.read_bytes() for p in settings.library_root.glob("*")}
    async with factory() as db:
        b = await save(
            db, settings, book(103, 101, 104, publisher="Example", published="2020-06-09")
        )
        art = covers.candidate(settings.data_dir / "tpb", image(88, 800), "Test")
        assert art["status"] == "Manual review required"
        await put(db, edition_key(1, b), dict(art, staging="tpb"))
        await db.commit()
        await actions(
            1, Action(action="approve", revision=1, volume=1, file=art["file"]), None, db, REQUEST
        )
        await actions(1, Action(action="assemble", revision=1), None, db, REQUEST)
    # A fresh worker, without an in-memory queue, must resume committed work.
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        info = await state(db, build_key(1, b))
        assert info.get("file"), info
        assert (await state(db, "publication"))["status"] == "Reader synchronized"
        assert (await shelf(1, None, db))["details"][1]["approved"]
        manifest = await state(db, info["manifest"])
        assert manifest["archive"] == info["file"]
        assert manifest["cover_pages"] == 1
        assert [m["ref"]["issue_id"] for m in manifest["issues"]] == [3, 1, 4]
        assert [(m["first_page"], m["last_page"]) for m in manifest["issues"]] == [
            (2, 3), (4, 5), (6, 7)
        ]
        assert all(m["complete"] for m in manifest["issues"])
    recovered = archive.recover_issue(settings.data_dir / "tpb", manifest, 1)
    with zipfile.ZipFile(recovered) as z:
        assert z.read("000001.png") == image(1)
        assert z.read("000002.png") == image(10)
        assert z.read("ComicInfo.xml") == b"<ComicInfo/>"
        assert z.testzip() is None
    assert recovered == archive.recover_issue(settings.data_dir / "tpb", manifest, 1)
    with pytest.raises(ValueError, match="absent"):
        archive.recover_issue(settings.data_dir / "tpb", manifest, 2)
    files = list(root.rglob("*.cbz"))
    assert len(files) == 2
    target = next(root.rglob("TPB*.cbz"))
    assert not target.stat().st_mode & 0o002
    with zipfile.ZipFile(target) as z:
        assert z.testzip() is None
        assert [z.read(n) for n in z.namelist()[:-1]] == [
            image(88, 800),
            *[image(i) for i in (3, 30, 1, 10, 4, 40)],
        ]
        xml = z.read("ComicInfo.xml").decode()
        assert "Locally assembled" in xml and ISBN in xml and "(TPBs)" in xml
    async with factory() as db:
        await actions(1, Action(action="assemble", revision=1, volume=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert (await state(db, build_key(1, b)))["file"] == info["file"]
    for mode, count in (("issues", 4), ("tpbs", 1), ("legacy", 0), ("latest", 2)):
        await publication.sync_reader(factory, Preferences(enabled=True, mode=mode), settings)
        assert len(list(root.rglob("*.cbz"))) == count
    assert originals == {p: p.read_bytes() for p in originals}
    async with factory() as db:
        assert len((await db.scalars(select(LibraryFile))).all()) == 5
        assert (await db.get(Issue, 5)).status == IssueStatus.SKIPPED


async def test_membership_recovery_rejects_incomplete_or_corrupt_tpb(library):
    factory, settings = library
    root = settings.data_dir / "tpb"
    async with factory() as db:
        b = await save(db, settings, book(101))
        await put(
            db, "settings", Preferences(enabled=True, automatic=True, preserve=False).model_dump()
        )
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        built = await state(db, build_key(1, b))
        manifest = await state(db, built["manifest"])
    assert not manifest["issues"][0]["complete"]
    with pytest.raises(ValueError, match="incomplete"):
        archive.recover_issue(root, manifest, 1)
    original = settings.library_root / "1.cbz"
    before = original.read_bytes()
    (root / manifest["archive"]).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        archive.verified_archive(root, manifest)
    assert original.read_bytes() == before


def test_exclusive_tpb_maintenance_lease(tmp_path):
    pytest.importorskip("fcntl")
    from pullbox.services.tpb.maintenance import runtime_lease

    with runtime_lease(tmp_path):
        with runtime_lease(tmp_path):
            with pytest.raises(RuntimeError, match="active"):
                with runtime_lease(tmp_path, exclusive=True):
                    pytest.fail("exclusive lease admitted while server active")
    with runtime_lease(tmp_path, exclusive=True):
        with pytest.raises(RuntimeError, match="active"):
            with runtime_lease(tmp_path):
                pytest.fail("server admitted during offline maintenance")
    with runtime_lease(tmp_path):
        pass


async def test_published_cover_refresh_and_komga_retry(library, httpx_mock):
    from pullbox.services.tpb import series_transfer, transfer

    factory, settings = library
    settings = settings.model_copy(update=dict(
        tpb_reader_root=None, tpb_komga_url="https://komga.test",
        tpb_komga_key="fixture", tpb_komga_library="abc"))
    async with factory() as db:
        b = await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    originals = {i: (settings.library_root / f"{i}.cbz").read_bytes() for i in (1, 2)}
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        await transfer.stage(db, settings, 1, 1, review["token"])
        await transfer.retire_sources(db, settings, review["token"])
        dest = Path(review["destination"])
        art = covers.candidate(settings.data_dir / "tpb", image(88, 800), "Test")
        await put(db, edition_key(1, b), dict(art, staging="tpb"))
        await db.commit()
        await actions(1, Action(action="approve", revision=1, volume=1, file=art["file"]), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        batch = await series_transfer.preview(db, settings, 1, "latest")
        assert batch["actions"][0]["action"] == "refresh", batch
        await series_transfer.apply(db, settings, 1, "latest", batch["token"])
        row = await transfer.journal(db, review["token"])
        assert row["current_sha256"] != review["sha256"]
        assert archive.checksum(dest) == row["current_sha256"]
        with zipfile.ZipFile(dest) as z:
            assert z.read(z.namelist()[0]) == image(88, 800)
        assert not (settings.library_root / "1.cbz").exists()
        assert not (await series_transfer.preview(db, settings, 1, "latest"))["actions"]
        opts = Preferences(enabled=True, komga=True)
        httpx_mock.add_response(url="https://komga.test/api/v1/libraries/abc/scan", method="POST", status_code=503)
        httpx_mock.add_response(url="https://komga.test/api/v1/libraries/abc/scan", method="POST", status_code=202)
        assert not await publication.scan_in_place(db, opts, settings)
        assert (await state(db, "in-place-scan"))["pending"]
        assert await publication.scan_in_place(db, opts, settings)
        assert not await publication.scan_in_place(db, opts, settings)
        await transfer.restore_sources(db, settings, review["token"])
        assert not dest.exists()
        for i in (1, 2):
            assert (settings.library_root / f"{i}.cbz").read_bytes() == originals[i]
            assert not await state(db, ownership.PREFIX + str(i))


async def test_supervised_automatic_transfer_and_mode_restore(library):
    from pullbox.services.tpb import automatic

    factory, settings = library
    settings = settings.model_copy(update={"tpb_reader_root": None})
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
        await put(db, "settings", Preferences(enabled=True, automatic=True, in_place=True, mode="latest").model_dump())
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert await automatic.queue(db, settings)
        queued = await state(db, automatic.KEY)
        assert queued["phase"] == "queued"
        assert (settings.library_root / "1.cbz").exists()
        assert await automatic.queue(db, settings)
        result = await automatic.apply_pending(db, settings)
        assert result["phase"] == "completed"
        assert not (settings.library_root / "1.cbz").exists()
        assert (settings.library_root / "3.cbz").exists()
        assert (await db.get(Issue, 1)).status == IssueStatus.OWNED
        assert not await automatic.queue(db, settings)
        await put(db, "settings", Preferences(enabled=True, in_place=True, mode="issues").model_dump())
        await db.commit()
        assert await automatic.queue(db, settings)
        assert (await automatic.apply_pending(db, settings))["phase"] == "completed"
        assert (settings.library_root / "1.cbz").exists()
        assert not await automatic.queue(db, settings)
        await put(db, "settings", Preferences(enabled=True, automatic=True, in_place=True, mode="latest").model_dump())
        await db.commit()
    # There is no second TPB to republish. Build it again from the restored issues.
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert await automatic.queue(db, settings)
        assert (await automatic.apply_pending(db, settings))["phase"] == "completed"
        assert not (settings.library_root / "1.cbz").exists()


async def test_reviewed_series_batch_latest_restore_and_resume(library, monkeypatch):
    from pullbox.services.tpb import series_transfer, transfer

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await series_transfer.preview(db, settings, 1, "latest")
        assert len(review["actions"]) == 1 and not review["blocked"]
        assert (await series_transfer.preview(db, settings, 1, "tpbs"))["actions"]
        with pytest.raises(ValueError, match="preview changed"):
            await series_transfer.apply(db, settings, 1, "latest", "wrong")
        original = transfer.retire_sources

        async def interrupted(*args, **kwargs):
            await original(*args, **kwargs)
            raise OSError("interrupted after retirement")

        with monkeypatch.context() as patch:
            patch.setattr(transfer, "retire_sources", interrupted)
            with pytest.raises(OSError, match="interrupted"):
                await series_transfer.apply(db, settings, 1, "latest", review["token"])
        result = await series_transfer.apply(db, settings, 1, "latest", review["token"])
        assert result["phase"] == "completed" and result["done"] == [0]
        assert not (settings.library_root / "1.cbz").exists()
        assert (settings.library_root / "3.cbz").exists()
        assert not (await series_transfer.preview(db, settings, 1, "latest"))["actions"]
        restore = await series_transfer.preview(db, settings, 1, "issues")
        assert restore["actions"][0]["action"] == "restore"
        await series_transfer.apply(db, settings, 1, "issues", restore["token"])
        assert (settings.library_root / "1.cbz").exists()
        # Reapply a previously restored individual transfer explicitly.
        next_review = await transfer.preview(db, settings, 1, 1)
        await transfer.stage(db, settings, 1, 1, next_review["token"])
        await transfer.retire_sources(db, settings, next_review["token"])
        assert not (settings.library_root / "1.cbz").exists()


async def test_transfer_shelf_and_reader_modes_after_retirement(library):
    from pullbox.services.tpb import transfer

    factory, settings = library
    async with factory() as db:
        b = await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        await transfer.stage(db, settings, 1, 1, review["token"])
        await transfer.retire_sources(db, settings, review["token"])
        entry = (await shelf(1, None, db))["details"][1]["transfers"][0]
        assert entry["phase"] == "retired"
        assert entry["token"] == review["token"]
        assert entry["issue_count"] == 2
        assert entry["manifest"] == (await state(db, build_key(1, b)))["manifest"]
        with pytest.raises(HTTPException, match="Restore"):
            await save(db, settings, book(101), 1)
    for mode, count in (("issues", 4), ("tpbs", 1), ("latest", 3), ("legacy", 0)):
        await publication.sync_reader(factory, Preferences(enabled=True, mode=mode), settings)
        assert len(list((settings.tpb_reader_root / "live").rglob("*.cbz"))) == count
    assert Path(review["destination"]).exists()
    assert not (settings.library_root / "1.cbz").exists()
    async with factory() as db:
        await transfer.restore_sources(db, settings, review["token"])
        assert not (await shelf(1, None, db))["details"][1]["transfers"]
        await save(db, settings, book(101), 1)


async def test_offline_conversion_and_read_only_preview(library):
    from argparse import Namespace

    from pullbox.api.v1.tpb import preview_transfer
    from pullbox.services.tpb.maintenance_cli import execute
    from pullbox.utilities.models import JobState, UtilityJob

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await preview_transfer(1, 1, None, db, settings)
        assert not Path(review["destination"]).exists()
        args = Namespace(command="convert", series=1, volume=1, token=review["token"])
        job = UtilityJob(id="busy", job_type="file_convert", display_name="Busy",
                         state=JobState.RUNNING)
        db.add(job)
        await db.commit()
        with pytest.raises(ValueError, match="utility jobs"):
            await execute(db, settings, args)
        assert (settings.library_root / "1.cbz").exists()
        await db.delete(job)
        await db.commit()
        result = await execute(db, settings, args)
        assert result["phase"] == "retired"
        assert not (settings.library_root / "1.cbz").exists()
        restored = await execute(db, settings, Namespace(command="restore", token=review["token"]))
        assert restored["phase"] == "restored"
        assert (settings.library_root / "1.cbz").exists()


async def test_published_tpb_reserved_from_native_discovery(library):
    from pullbox.core.collection_scanner import CollectionScanner
    from pullbox.services.db_check_service import register_stale_library_file
    from pullbox.services.tpb import scan_guard, transfer
    from pullbox.utilities.executors.db_check_cleanup import detect_stale_files

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        await transfer.stage(db, settings, 1, 1, review["token"])
        dest = Path(review["destination"])
        other = dest.with_name("Commercial TPB 99.cbz")
        other.write_bytes(dest.read_bytes())
        reserved = await scan_guard.reserved_paths(db)
        assert reserved == frozenset({dest})
        scanner = CollectionScanner(excluded_paths=reserved)
        inventory = await scanner.inventory(settings.library_root)
        assert inventory.file_count == 6
        discovered = [series async for series in scanner.scan(settings.library_root)]
        files = {f.file_path for series in discovered for f in series.files}
        assert str(dest) not in files
        assert str(other) in files
        explicit = await scanner.scan_files([str(dest), str(other)], root_path=settings.library_root)
        assert {f.file_path for series in explicit for f in series.files} == {str(other)}
        known = {str(p) for p in reserved}
        stale = detect_stale_files(settings.library_root, known)
        assert str(dest) not in {x["path"] for x in stale}
        assert str(other) in {x["path"] for x in stale}
        assert await register_stale_library_file(db, file_path_str=str(dest)) is None
        assert not await db.scalar(select(LibraryFile.id).where(LibraryFile.file_path == str(dest)))
        # A corrupt reserved artifact still cannot become a new individual issue.
        dest.write_bytes(b"corrupt")
        assert await scan_guard.reserved_paths(db) == reserved
        assert await register_stale_library_file(db, file_path_str=str(dest)) is None


async def test_transfer_retirement_restart_and_exact_restore(library, monkeypatch):
    from pullbox.services.tpb import transfer

    factory, settings = library
    originals = {i: (settings.library_root / f"{i}.cbz").read_bytes() for i in (1, 2)}
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        token = review["token"]
        await transfer.stage(db, settings, 1, 1, token)
        remove = transfer.remove_checked

        def interrupted(path, sha):
            if path.name == "2.cbz":
                raise OSError("simulated interruption")
            remove(path, sha)

        with monkeypatch.context() as patch:
            patch.setattr(transfer, "remove_checked", interrupted)
            with pytest.raises(OSError, match="interruption"):
                await transfer.retire_sources(db, settings, token)
        assert (await state(db, "transfer:" + token))["phase"] == "retiring"
        assert not (settings.library_root / "1.cbz").exists()
        assert (settings.library_root / "2.cbz").exists()
    async with factory() as db:
        result = await transfer.retire_sources(db, settings, token)
        assert result["phase"] == "retired"
        assert await transfer.retire_sources(db, settings, token) == result
        for i in (1, 2):
            assert not (settings.library_root / f"{i}.cbz").exists()
            assert (await db.get(Issue, i)).status == IssueStatus.OWNED
            assert not await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == i))
            assert i in await ownership.verified_sources(db, settings.data_dir, {i})
        assert Path(review["destination"]).exists()
        result = await transfer.restore_sources(db, settings, token)
        assert result["phase"] == "restored"
        assert not Path(review["destination"]).exists()
        assert await transfer.restore_sources(db, settings, token) == result
        for i in (1, 2):
            assert (settings.library_root / f"{i}.cbz").read_bytes() == originals[i]
            assert await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == i))
            assert (await db.get(Issue, i)).status == IssueStatus.OWNED
            assert not await state(db, ownership.PREFIX + str(i))


async def test_in_place_transfer_staging_is_verified_and_non_destructive(library):
    from pullbox.services.tpb import transfer

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    original = settings.library_root / "1.cbz"
    before = original.read_bytes()
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        assert len(review["sources"]) == 2
        assert review["sources"][0]["sha256"] == archive.checksum(original)
        assert not Path(review["destination"]).exists()
        with pytest.raises(ValueError, match="preview changed"):
            await transfer.stage(db, settings, 1, 1, "wrong")
        original.write_bytes(b"changed")
        with pytest.raises(ValueError, match="changed since assembly"):
            await transfer.preview(db, settings, 1, 1)
        original.write_bytes(before)
        result = await transfer.stage(db, settings, 1, 1, review["token"])
        assert result["phase"] == "staged"
        assert archive.checksum(Path(review["destination"])) == review["sha256"]
        assert original.read_bytes() == before
        assert Path(result["backups"][0]["path"]).read_bytes() == before
        assert (await db.get(Issue, 1)).status == IssueStatus.OWNED
        assert await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == 1))
        assert await transfer.stage(db, settings, 1, 1, review["token"]) == result
        assert (await state(db, "transfer:" + review["token"])) == result
        f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 1))
        from pullbox.models.library import LibraryFileStorageMode
        f.storage_mode = LibraryFileStorageMode.REFERENCED
        await db.commit()
        with pytest.raises(ValueError, match="Referenced"):
            await transfer.preview(db, settings, 1, 1)


async def test_tpb_sources_rebuild_and_wanted_search_exclusions(library, monkeypatch):
    from pullbox.services import search_targets
    from pullbox.services.tpb.maps import Ref, catalog, eligible

    factory, settings = library
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    async with factory() as db:
        b = await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        built = await state(db, build_key(1, b))
        issue = await db.get(Issue, 1)
        await ownership.register(db, settings.data_dir, issue, built["manifest"])
        f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 1))
        await db.delete(f)
        (settings.library_root / "1.cbz").unlink()
        issue.status = IssueStatus.WANTED
        await db.commit()
        items = await catalog(db, 1, [Ref(issue_id=1)], data_dir=settings.data_dir)
        assert items[1]["tpb_owned"] and items[1]["owned"]
        assert eligible(b, items)
        assert not await search_targets.load_series_wanted_search_targets(db, 1)
        assert not await search_targets.load_wanted_issue_search_targets_by_ids(db, [1])
        assert not any(
            target.issue_id == 1
            for target in await search_targets.load_wanted_issue_search_targets(db)
        )
        paths, _ = await worker.snapshot(db, b, settings.data_dir)
        with zipfile.ZipFile(paths[0]) as z:
            assert z.read("000001.png") == image(1)
        assert paths[1] == settings.library_root / "2.cbz"
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        rebuilt = await state(db, build_key(1, b))
        assert rebuilt["file"] == built["file"]
        assert not rebuilt.get("error")
        assert (await db.get(Issue, 1)).status == IssueStatus.OWNED
        (settings.data_dir / "tpb" / built["file"]).write_bytes(b"corrupt")
        (await db.get(Issue, 1)).status = IssueStatus.WANTED
        await db.commit()
        assert [t.issue_id for t in await search_targets.load_series_wanted_search_targets(db, 1)] == [1]


async def test_explicit_tpb_ownership_reconciliation(library):
    factory, settings = library
    async with factory() as db:
        b = await save(db, settings, book(101, 102))
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        built = await state(db, build_key(1, b))
        issue = await db.get(Issue, 1)
        second = await db.get(Issue, 2)
        await ownership.register(db, settings.data_dir, issue, built["manifest"])
        # Simulate a future successful transfer, not a destructive production action.
        for i in (1, 2):
            f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
            await db.delete(f)
            (settings.library_root / f"{i}.cbz").unlink()
        issue.status = IssueStatus.WANTED
        second.status = IssueStatus.WANTED
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert (await db.get(Issue, 1)).status == IssueStatus.OWNED
        # Assembly alone does not enroll an issue or reverse a deliberate deletion.
        assert (await db.get(Issue, 2)).status == IssueStatus.WANTED
        issue = await db.get(Issue, 1)
        issue.status = IssueStatus.SKIPPED
        issue.manual_skip = True
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        issue = await db.get(Issue, 1)
        assert issue.status == IssueStatus.SKIPPED
        issue.manual_skip = False
        issue.status = IssueStatus.OWNED
        await db.commit()
    (settings.data_dir / "tpb" / built["file"]).write_bytes(b"corrupt")
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert (await db.get(Issue, 1)).status == IssueStatus.WANTED


async def test_import_rechecks_skips_and_missing(library):
    factory, settings = library
    async with factory() as db:
        (await db.get(Issue, 5)).manual_skip = True
        b = await save(db, settings, book(101, 105, missing_extras="Afterword"))
        with pytest.raises(HTTPException):
            await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
        await put(
            db, "settings", Preferences(enabled=True, automatic=True, mode="latest").model_dump()
        )
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert not (await state(db, build_key(1, b))).get("file")
        (await db.get(Issue, 5)).manual_skip = False
        (await db.get(Issue, 5)).status = IssueStatus.OWNED
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert "extras missing" in (await state(db, build_key(1, b)))["status"]
    live = settings.tpb_reader_root / "live"
    assert len(list(live.rglob("*.cbz"))) == 5
    assert not list(live.rglob("TPB*.cbz"))


def test_reader_no_clobber_and_crash_replay(tmp_path):
    src = tmp_path / "src.cbz"
    src.write_bytes(b"test")
    dest = tmp_path / "live/book.cbz"
    intent = publication.prepare(tmp_path, "book.cbz", src, None, None)
    publication.publish(tmp_path, "book.cbz", src, intent)
    assert not os.path.samefile(src, dest)
    with pytest.raises(ValueError):
        publication.prepare(tmp_path, "book.cbz", src, None, None)
    pending = publication.prepare(tmp_path, "book.cbz", src, None, intent)
    complete = publication.publish(tmp_path, "book.cbz", src, pending)
    assert publication.prepare(tmp_path, "book.cbz", src, None, complete) is None
    dest.write_bytes(b"external")
    with pytest.raises(ValueError):
        publication.retire(tmp_path, "book.cbz", complete)
    assert dest.read_bytes() == b"external"


@pytest.mark.parametrize("member", ["../page.png", "broken.png", "unexpected.exe"])
def test_bad_sources_never_publish(tmp_path, member):
    path = tmp_path / "input.cbz"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(member, b"not an image")
    with pytest.raises((OSError, ValueError)):
        archive.assemble(tmp_path, "S", book(101).model_dump(), [path], ["1"], "", Preferences())
    assert list(tmp_path.iterdir()) == [path]


def test_cover_quality_cache_and_editions(tmp_path):
    low = covers.candidate(tmp_path, image(1), "upload")
    assert low["status"] == "Low resolution"
    assert low["thumb"] != covers.candidate(tmp_path, image(100), "upload")["thumb"]
    b = book(101, published="2020-02-04", publisher="Example").model_dump(mode="json")
    for fmt in ("Deluxe", "Hardcover", "Variant", "Omnibus", "Compendium"):
        assert (
            covers.proof("S", b, "S Vol. 1 Origins", "Example", "2020", "en", ISBN, fmt)
            == "Wrong edition"
        )
    assert (
        covers.proof("S", b, "S Vol. 1 Origins", "Example", "2020", "en", ISBN, "Paperback")
        == "Official cover verified"
    )
    assert (
        covers.proof("S", b, "S Vol. 2 Origins", "Example", "2020", "en", ISBN, "Paperback")
        == "Wrong edition"
    )
    for url in ("http://localhost", "https://127.0.0.1/", "https://books.google.com@evil.test"):
        with pytest.raises(ValueError):
            covers.allowed(url)


async def test_discover_missing_isbn_then_cover_without_changing_boundaries(library, httpx_mock, monkeypatch):
    from pullbox.services.tpb.maps import isbn_key

    monkeypatch.setattr(covers, "_last_request", {})
    monkeypatch.setattr(covers, "_cooldown", {})
    factory, settings = library
    async with factory() as db:
        b = await save(db, settings, Book(volume=1, title="Origins", publisher="Example",
                        published="2020-02-04", issues=[{"comicvine_id":101}]))
        await actions(1, Action(action="find", volume=1, revision=1), None, db, REQUEST)
    edition = {"title":"Series 1 Vol. 1 Origins", "isbn_13":[ISBN],
               "publishers":["Example"], "publish_date":"2020",
               "languages":[{"key":"/languages/eng"}], "physical_format":"Paperback"}
    httpx_mock.add_response(json={"docs":[{"edition_key":["OL1M"]}]})
    httpx_mock.add_response(url="https://openlibrary.org/books/OL1M.json", json=edition)
    httpx_mock.add_response(url=f"https://openlibrary.org/isbn/{ISBN}.json", json=edition)
    httpx_mock.add_response(content=image(99, 1600))
    await worker.cycle(factory, settings, "cover")
    async with factory() as db:
        result = await state(db, isbn_key(1, b))
        assert result["isbn"] == ISBN
        assert (await db.get(TPBPlan, 1)).books[0]["isbn"] == ""
        assert (await db.get(TPBPlan, 1)).revision == 1
        art = await state(db, edition_key(1, b))
        assert art["status"] == "Official cover verified"
        assert art["quality"] == "Preferred"
        data = await shelf(1, None, db)
        assert data["details"][1]["isbn_info"]["isbn"] == ISBN
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        build = await state(db, build_key(1, b))
        with zipfile.ZipFile(settings.data_dir / "tpb" / build["file"]) as z:
            assert ISBN in z.read("ComicInfo.xml").decode()


async def test_isbn_only_rejects_ambiguous_editions(tmp_path, httpx_mock, monkeypatch):
    from pullbox.services.tpb import isbn

    monkeypatch.setattr(covers, "_last_request", {})
    monkeypatch.setattr(covers, "_cooldown", {})
    b = Book(volume=1,title="Origins",publisher="Example",published="2020-02-04").model_dump(mode="json")
    edition = {"title":"S Vol. 1 Origins", "publishers":["Example"], "publish_date":"2020",
               "languages":[{"key":"/languages/eng"}], "physical_format":"Paperback"}
    httpx_mock.add_response(json={"docs":[{"edition_key":["OL1M","OL2M"]}]})
    httpx_mock.add_response(json={**edition,"isbn_13":[ISBN]})
    httpx_mock.add_response(json={**edition,"isbn_13":["9781569319000"]})
    result = await isbn.discover("S", b)
    assert not result.get("isbn") and "Multiple" in result["status"]


async def test_isbn_discovery_and_fallback(tmp_path, httpx_mock):
    b = book(101, published="2020-02-04", publisher="Example").model_dump(mode="json")
    httpx_mock.add_response(
        json={
            "title": "S Vol. 1 Origins",
            "isbn_13": [ISBN],
            "publishers": ["Example"],
            "publish_date": "2020",
            "languages": [{"key": "/languages/eng"}],
            "physical_format": "Paperback",
        }
    )
    httpx_mock.add_response(content=image(99, 800))
    result = await covers.discover(None, tmp_path, "S", b)
    assert result["status"] == "Official cover verified"
    assert result["provider"] == "Open Library"
    httpx_mock.add_response(status_code=503)
    httpx_mock.add_response(
        json={
            "items": [
                {
                    "volumeInfo": {
                        "title": "S",
                        "industryIdentifiers": [{"identifier": ISBN}],
                        "imageLinks": {"large": "https://books.google.com/a"},
                    }
                }
            ]
        }
    )
    httpx_mock.add_response(content=image(50))
    assert (await covers.discover(None, tmp_path, "S", b))["provider"] == "Google Books"


async def test_worker_wakes_only_after_import_commit(library):
    import asyncio

    factory, _ = library
    wake = asyncio.Event()
    with worker.import_notifications(wake):
        async with factory() as db:
            (await db.get(Issue, 5)).status = IssueStatus.OWNED
            await db.flush()
            assert not wake.is_set()
            await db.rollback()
            await asyncio.sleep(0)
            assert not wake.is_set()
            (await db.get(Issue, 5)).status = IssueStatus.OWNED
            await db.commit()
            await asyncio.wait_for(wake.wait(), timeout=2)


async def test_komga_only_scans_after_successful_change(library, httpx_mock):
    factory, settings = library
    settings = settings.model_copy(
        update=dict(
            tpb_komga_url="https://komga.test", tpb_komga_key="fixture", tpb_komga_library="abc"
        )
    )
    assert "tpb_komga_key" not in settings.model_dump()
    httpx_mock.add_response(
        url="https://komga.test/api/v1/libraries/abc/scan",
        method="POST",
        match_headers={"X-API-Key": "fixture"},
        status_code=202,
    )
    opts = Preferences(enabled=True, mode="issues", komga=True)
    await publication.sync_reader(factory, opts, settings)
    await publication.sync_reader(factory, opts, settings)
    assert len(httpx_mock.get_requests()) == 1


async def test_existing_tpb_cover_against_isbn(library, httpx_mock):
    factory, settings = library
    async with factory() as db:
        (await db.get(Issue, 4)).issue_type = IssueType.TPB
        await db.commit()
    b = book(101, collection_cv=104, publisher="Example", published="2020-01-01").model_dump(
        mode="json"
    )
    with zipfile.ZipFile(settings.library_root / "4.cbz", "w") as z:
        z.writestr("1.png", image(77, 800))
    httpx_mock.add_response(
        json={
            "title": "Series 1 Vol. 1 Origins",
            "isbn_13": [ISBN],
            "publishers": ["Example"],
            "publish_date": "2020",
            "languages": [{"key": "/languages/eng"}],
            "physical_format": "Paperback",
        }
    )
    httpx_mock.add_response(content=image(77, 800))
    result = await covers.discover(factory, settings.data_dir / "tpb", "Series 1", b)
    assert result["status"] == "Existing cover verified"
    assert result["provider"] == "Existing collection"


async def test_pending_replacement_never_strips_original_art(library):
    factory, settings = library
    root = settings.data_dir / "tpb"
    async with factory() as db:
        b = await save(db, settings, book(101))
        first = covers.candidate(root, image(50, 800), "Open Library", "Official cover verified")
        key = edition_key(1, b)
        await put(db, key, {**first, "staging": "tpb"})
        await put(db, "settings", Preferences(enabled=True, automatic=True).model_dump())
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        before = await state(db, build_key(1, b))
        assert before["cover"] == first["file"]
        next_art = covers.candidate(root, image(60, 800), "Upload")
        pending = covers.preview(await state(db, key), {**next_art, "staging": "tpb"})
        await put(db, key, pending)
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert await state(db, build_key(1, b)) == before
        with pytest.raises(HTTPException):
            await actions(
                1,
                Action(action="approve", volume=1, revision=1, file=first["file"]),
                None,
                db,
                REQUEST,
            )
        await actions(
            1,
            Action(action="approve", volume=1, revision=1, file=next_art["file"]),
            None,
            db,
            REQUEST,
        )
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        after = await state(db, build_key(1, b))
        assert after["file"] != before["file"]
        with zipfile.ZipFile(root / after["file"]) as z:
            assert z.read("000001.png") == image(60, 800)
            assert len(z.namelist()) == 4


async def test_rate_limit_honored_across_jobs(tmp_path, httpx_mock, monkeypatch):
    monkeypatch.setattr(covers, "_cooldown", {})
    httpx_mock.add_response(status_code=429, headers={"Retry-After": "90"})
    for _ in range(2):
        result = await covers.discover(
            None, tmp_path, "Series", book(101).model_dump(), "https://www.dc.com/example.jpg"
        )
        assert result["status"] == "Rate limited"
    assert len(httpx_mock.get_requests()) == 1


async def test_per_series_override_and_estimate_guard(library):
    factory, settings = library
    async with factory() as db:
        b = await save(db, settings, book(101, confidence="estimated"), mode="issues")
        await put(
            db, "settings", Preferences(enabled=True, mode="tpbs", automatic=True).model_dump()
        )
        await db.commit()
    await worker.cycle(factory, settings, "build")
    assert len(list((settings.tpb_reader_root / "live").rglob("*.cbz"))) == 2
    async with factory() as db:
        assert not await state(db, build_key(1, b))


def test_symlink_escape_and_reader_root_guard(tmp_path):
    dest = tmp_path / "live"
    dest.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        archive.safe(tmp_path, "live/test.cbz")
    with pytest.raises(ValueError):
        archive.safe(tmp_path, "../elsewhere.cbz")


async def online_setup(library, mode="latest", ids=(101, 102)):
    factory, settings = library
    settings = settings.model_copy(update={"tpb_reader_root": None})
    async with factory() as db:
        b = await save(db, settings, book(*ids))
        await put(
            db,
            "settings",
            Preferences(enabled=True, automatic=True, in_place=True, mode=mode).model_dump(),
        )
        await db.commit()
    return factory, settings, b


async def set_mode(factory, mode):
    async with factory() as db:
        await put(
            db,
            "settings",
            Preferences(enabled=True, automatic=True, in_place=True, mode=mode).model_dump(),
        )
        await db.commit()


async def test_online_exclusion_download_import_and_request(library, monkeypatch):
    import asyncio

    from pullbox.core.library_admission import LibraryAdmissionMiddleware
    from pullbox.services.tpb import automatic, maintenance, transfer
    from pullbox.tasks import download_task, issue_import_task

    factory, settings, _ = await online_setup(library)
    started, release = asyncio.Event(), asyncio.Event()
    entered = []
    original = transfer.stage

    async def stage(*args):
        started.set()
        await release.wait()
        return await original(*args)

    async def download(*args, **kwargs):
        entered.append("download")

    async def app(scope, receive, send):
        entered.append(scope["path"])

    async def importing(*args, **kwargs):
        entered.append("import")
        raise asyncio.CancelledError

    monkeypatch.setattr(download_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(download_task._download_queue, "process_completed", download)
    monkeypatch.setattr(issue_import_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(issue_import_task, "prepare_manual_issue_import", importing)
    monkeypatch.setattr(transfer, "stage", stage)
    middleware = LibraryAdmissionMiddleware(app)
    with maintenance.serving(settings):
        with pytest.raises(RuntimeError):
            with maintenance.runtime_lease(settings.data_dir, exclusive=True):
                pytest.fail("concurrent offline writer")
        publication_task = asyncio.create_task(worker.cycle(factory, settings, "build"))
        await asyncio.wait_for(started.wait(), 5)
        tasks = [
            asyncio.create_task(download_task.process_completed()),
            asyncio.create_task(
                issue_import_task._run_issue_import(1, {"file_path": "/tmp/test.cbz"})
            ),
            asyncio.create_task(
                middleware(
                    {"type": "http", "path": "/api/v1/library", "method": "POST"}, None, None
                )
            ),
        ]
        await middleware({"type": "http", "path": "/ping", "method": "GET"}, None, None)
        await asyncio.sleep(0)
        assert entered == ["/ping"]
        publication_task.cancel()
        await asyncio.sleep(0)
        assert not publication_task.done() and entered == ["/ping"]
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await publication_task
        await asyncio.gather(*tasks, return_exceptions=True)
        assert sorted(entered) == ["/api/v1/library", "/ping", "download", "import"]
        async with factory() as db:
            assert (await state(db, automatic.KEY))["phase"] == "completed"
        assert len(list(settings.library_root.glob("TPB*.cbz"))) == 1


async def test_online_waits_for_inflight_job_and_rechecks_database(library, monkeypatch):
    import asyncio

    from pullbox.services.tpb import automatic, maintenance
    from pullbox.tasks import download_task

    factory, settings, _ = await online_setup(library)
    entered, release = asyncio.Event(), asyncio.Event()

    async def downloading(*args, **kwargs):
        entered.set()
        await release.wait()

    async def pending(_db):
        raise ValueError("Pending import")

    monkeypatch.setattr(download_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(download_task._download_queue, "process_completed", downloading)
    with maintenance.serving(settings):
        task = asyncio.create_task(download_task.process_completed())
        await entered.wait()
        try:
            await worker.cycle(factory, settings, "build")
            async with factory() as db:
                assert (await state(db, automatic.KEY))["phase"] == "queued"
            assert (settings.library_root / "1.cbz").exists()
        finally:
            release.set()
            await task
        with monkeypatch.context() as patch:
            patch.setattr(automatic, "require_idle", pending)
            await automatic.reconcile(factory, settings, resume_only=True)
        async with factory() as db:
            assert (await state(db, automatic.KEY))["phase"] == "deferred"
            assert (settings.library_root / "1.cbz").exists()


async def test_online_private_issues_reversible_and_collectible(library, monkeypatch):
    from pullbox.services import search_targets
    from pullbox.services.tpb import automatic, maintenance

    factory, settings, _ = await online_setup(library, "tpbs", (101,))
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    folder = settings.library_root
    originals = {i: (folder / f"{i}.cbz").read_bytes() for i in (1, 2)}
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            status = await state(db, automatic.KEY)
            assert status["phase"] == "completed", status["status"]
            assert not (folder / "2.cbz").exists()
            assert (folder / "3.cbz").exists()
            assert len(list(folder.glob("TPB*.cbz"))) == 1
            assert (await db.get(Issue, 2)).status == IssueStatus.OWNED
            assert (await shelf(1, None, db))["items"][2]["parked"]
            (await db.get(Issue, 2)).status = IssueStatus.WANTED
            await db.commit()
            assert not await search_targets.load_series_wanted_search_targets(db, 1)
        await set_mode(factory, "latest")
        await worker.cycle(factory, settings, "build")
        assert (folder / "2.cbz").read_bytes() == originals[2]
        assert not (folder / "1.cbz").exists()
        await set_mode(factory, "tpbs")
        await worker.cycle(factory, settings, "build")
        assert not (folder / "2.cbz").exists()
        async with factory() as db:
            draft = Draft(books=[book(101), book(102).model_copy(update={"volume": 2})], revision=1)
            draft.token = (await boundaries(1, draft, None, db, settings, REQUEST))["token"]
            await boundaries(1, draft, None, db, settings, REQUEST)
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            status = await state(db, automatic.KEY)
            assert len(list(folder.glob("TPB*.cbz"))) == 2, status
            assert "park" not in await state(db, ownership.PREFIX + "2")
        await set_mode(factory, "legacy")
        await worker.cycle(factory, settings, "build")
        assert not list(folder.glob("TPB*.cbz"))
        for i in (1, 2):
            assert_rebuilt(folder / f"{i}.cbz", originals[i])
        assert not list(settings.data_dir.rglob("*.cbz"))


def assert_rebuilt(path, original):
    with zipfile.ZipFile(io.BytesIO(original)) as before, zipfile.ZipFile(path) as after:
        names = sorted(
            (n for n in before.namelist() if n.endswith(".png")), key=lambda n: int(Path(n).stem)
        )
        assert after.namelist() == [f"{i:06}.png" for i in range(1, len(names) + 1)] + [
            "ComicInfo.xml"
        ]
        assert after.testzip() is None
        assert after.read("ComicInfo.xml") == before.read("ComicInfo.xml")
        for i, name in enumerate(names, 1):
            assert after.read(f"{i:06}.png") == before.read(name)


async def publish_legacy_copy(factory, settings):
    """Simulate an existing pre-index transfer with its original private backup."""
    from pullbox.services.tpb import transfer

    async with factory() as db:
        await put(db, "settings", Preferences(enabled=True, automatic=True).model_dump())
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        assert not review.get("single_copy")
        await transfer.stage(db, settings, 1, 1, review["token"])
        await transfer.retire_sources(db, settings, review["token"])
        await put(
            db, "settings", Preferences(enabled=True, in_place=True, mode="latest").model_dump()
        )
        await db.commit()


async def test_online_repair_missing_and_refuse_corrupt(library):
    from pullbox.services.tpb import automatic, maintenance

    factory, settings, _ = await online_setup(library)
    await publish_legacy_copy(factory, settings)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        original = dest.read_bytes()
        dest.unlink()
        await worker.cycle(factory, settings, "build")
        assert dest.read_bytes() == original
        dest.write_bytes(b"unrelated")
        await worker.cycle(factory, settings, "build")
        assert dest.read_bytes() == b"unrelated"
        async with factory() as db:
            assert "corrupt" in (await state(db, automatic.KEY))["status"]
            assert (await db.get(Issue, 1)).status == IssueStatus.OWNED


async def test_online_restart_resumes_durable_retirement(library, monkeypatch):
    from pullbox.services.tpb import maintenance, transfer

    class PowerLoss(BaseException):
        pass

    factory, settings, _ = await online_setup(library)
    remove = transfer.remove_checked

    def cut(path, sha):
        remove(path, sha)
        raise PowerLoss

    with maintenance.serving(settings), monkeypatch.context() as patch:
        patch.setattr(transfer, "remove_checked", cut)
        with pytest.raises(PowerLoss):
            await worker.cycle(factory, settings, "build")
    assert not (settings.library_root / "1.cbz").exists()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        assert not (settings.library_root / "2.cbz").exists()
        assert len(list(settings.library_root.glob("TPB*.cbz"))) == 1
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert (settings.library_root / "1.cbz").exists()
        assert (settings.library_root / "2.cbz").exists()


async def test_online_read_only_is_not_retired(library):
    from pullbox.services.tpb import maintenance

    factory, settings, _ = await online_setup(library, "tpbs")
    source = settings.library_root / "1.cbz"
    source.chmod(0o444)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
    assert source.is_file()
    assert (settings.library_root / "2.cbz").exists()
    assert not list(settings.library_root.glob("TPB*.cbz"))


async def test_online_rejects_tpb_grabs_and_duplicate_acquisition(library, monkeypatch):
    from pullbox.services import search_targets
    from pullbox.services.import_file_execution import _load_owned_issue_ids
    from pullbox.services.tpb import maintenance
    from pullbox.services.tpb.acquisition import acquisition_blocker

    factory, settings, _ = await online_setup(library)
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    async with factory() as db:
        assert await acquisition_blocker(db, 1, "Series 1 Vol. 1 TPB (2026).cbz")
        assert await acquisition_blocker(db, 1, "Series 1 Trade Paperback")
        assert not await acquisition_blocker(db, 3, "Series 2 Annual 001 (2026).cbz")
        issue = await db.get(Issue, 5)
        issue.issue_type = IssueType.TPB
        issue.status = IssueStatus.WANTED
        await db.commit()
        assert not await search_targets.load_issue_search_target(db, 5)
        assert not await search_targets.load_series_wanted_search_targets(db, 2)
        assert not await search_targets.load_wanted_issue_search_targets_by_ids(db, [5])
        assert await acquisition_blocker(db, 5, "Series 2 #1")
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert await acquisition_blocker(db, 1, "Series 1 001.cbz")
        assert await _load_owned_issue_ids(db, {1, 2}) == {1, 2}


async def test_online_reused_file_id_and_damaged_staging_preserve_ownership(library):
    from pullbox.services.tpb import maintenance

    factory, settings, b = await online_setup(library)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            built = await state(db, build_key(1, b))
            (settings.data_dir / "tpb" / built["file"]).write_bytes(b"damaged")
            assert set(await ownership.verified_sources(db, settings.data_dir)) == {1, 2}
            # Simulate a new import reusing the old row ID.
            unrelated = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 3))
            unrelated.id = 1
            await db.commit()
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            assert (await db.get(LibraryFile, 1)).issue_id == 3
            for i in (1, 2):
                assert (await db.get(Issue, i)).status == IssueStatus.OWNED
                path = await db.scalar(
                    select(LibraryFile.file_path).where(LibraryFile.issue_id == i)
                )
                assert Path(path) == settings.library_root / f"{i}.cbz"
                assert zipfile.is_zipfile(path)


async def test_online_cover_refresh_scans_outside_lock_and_retries(library, httpx_mock):
    import httpx

    from pullbox.core.library_admission import library as admission
    from pullbox.services.tpb import maintenance

    factory, settings, b = await online_setup(library)
    settings = settings.model_copy(
        update={
            "tpb_komga_url": "https://komga.test",
            "tpb_komga_key": "fixture",
            "tpb_komga_library": "abc",
        }
    )
    responses = iter([503, 202, 202])

    def scan(request):
        with admission.try_publish() as available:
            assert available
        return httpx.Response(next(responses))

    httpx_mock.add_callback(
        scan, url="https://komga.test/api/v1/libraries/abc/scan", method="POST", is_reusable=True
    )
    async with factory() as db:
        await put(
            db,
            "settings",
            Preferences(
                enabled=True, automatic=True, in_place=True, mode="latest", komga=True
            ).model_dump(),
        )
        await db.commit()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        previous = archive.checksum(dest)
        async with factory() as db:
            assert (await state(db, "in-place-scan"))["pending"]
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            assert not (await state(db, "in-place-scan"))["pending"]
            art = covers.candidate(settings.data_dir / "tpb", image(90, 800), "Test")
            await put(db, edition_key(1, b), dict(art, staging="tpb"))
            await db.commit()
            await actions(
                1,
                Action(action="approve", revision=1, volume=1, file=art["file"]),
                None,
                db,
                REQUEST,
            )
        await worker.cycle(factory, settings, "build")
        await worker.cycle(factory, settings, "build")
        assert archive.checksum(dest) != previous
        assert len(httpx_mock.get_requests()) == 3
        with zipfile.ZipFile(dest) as cbz:
            assert cbz.read(cbz.namelist()[0]) == image(90, 800)
            assert len([n for n in cbz.namelist() if n.endswith(".png")]) == 5


async def test_online_links_original_from_older_transfer_journal(library):
    from pullbox.services.tpb import maintenance

    factory, settings, b = await online_setup(library)
    await publish_legacy_copy(factory, settings)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            key = ownership.PREFIX + "1"
            old = await state(db, key)
            backup = Path(old.pop("original")["path"])
            await put(db, key, old)
            await db.commit()
            build = await state(db, build_key(1, b))
            (settings.data_dir / "tpb" / build["file"]).unlink()
        await set_mode(factory, "latest")
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            issue = await db.get(Issue, 1)
            assert issue.status == IssueStatus.OWNED
            assert await ownership.recovered_source(db, settings.data_dir, issue) == backup
            assert (await state(db, key))["original"]["path"] == str(backup)


async def test_online_find_isbn_only_refreshes_published_metadata(library, monkeypatch):
    import asyncio

    from pullbox.services.tpb import isbn, maintenance

    async def discover(*args):
        return {"isbn": ISBN, "status": "ISBN verified"}

    async def unexpected_cover(*args):
        pytest.fail("ISBN-only discovery must not request artwork")

    monkeypatch.setattr(isbn, "discover", discover)
    monkeypatch.setattr(worker, "discover", unexpected_cover)
    factory, settings = library
    settings = settings.model_copy(update={"tpb_reader_root": None})
    async with factory() as db:
        await save(db, settings, book(101).model_copy(update={"isbn": ""}))
        await put(
            db, "settings", Preferences(enabled=True, in_place=True, mode="latest").model_dump()
        )
        await db.commit()
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        async with factory() as db:
            await actions(1, Action(action="find_isbn", volume=1, revision=1), None, db, REQUEST)
        signal = asyncio.Event()
        await worker.cycle(factory, settings, "cover", signal)
        assert signal.is_set()
        await worker.cycle(factory, settings, "build")
        with zipfile.ZipFile(dest) as cbz:
            assert ISBN in cbz.read("ComicInfo.xml").decode()


async def test_online_replans_when_import_changed_queued_sources(library):
    from pullbox.core.library_admission import library as admission
    from pullbox.services.tpb import automatic, maintenance

    factory, settings, _ = await online_setup(library)
    with maintenance.serving(settings):
        async with admission.operation():
            await worker.cycle(factory, settings, "build")
            async with factory() as db:
                assert (await state(db, automatic.KEY))["phase"] == "queued"
            path = settings.library_root / "2.cbz"
            with zipfile.ZipFile(path, "a") as z:
                z.writestr("nested/11.png", image(98))
            changed = path.read_bytes()
        await automatic.reconcile(factory, settings, resume_only=True)
        assert path.read_bytes() == changed
        async with factory() as db:
            assert (await state(db, automatic.KEY))["phase"] == "review"
        await worker.cycle(factory, settings, "build")
        assert not path.exists()
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert_rebuilt(path, changed)


async def test_single_copy_index_restore_rebuild_and_download(library, monkeypatch):
    import hashlib

    from pullbox.api.v1.tpb import media
    from pullbox.services.tpb import maintenance
    from pullbox.services.tpb.scan_guard import reserved_paths

    factory, settings, b = await online_setup(library)
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    folder = settings.library_root
    originals = {i: (folder / f"{i}.cbz").read_bytes() for i in (1, 2)}
    async with factory() as db:
        cover = covers.candidate(settings.data_dir / "tpb", image(55, 800), "Test")
        await put(db, edition_key(1, b), dict(cover, staging="tpb"))
        await db.commit()
        await actions(
            1, Action(action="approve", revision=1, volume=1, file=cover["file"]), None, db, REQUEST
        )

    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = folder.glob("TPB*.cbz")
        sha = archive.checksum(dest)
        with zipfile.ZipFile(dest) as volume:
            index = json.loads(volume.read("Pullbox.json"))
            assert index["cover_pages"] == 1
            assert volume.read("000001.png") == image(55, 800)
            for i, entry in enumerate(index["issues"], 1):
                assert entry["ref"]["issue_id"] == i
                assert (entry["first_page"], entry["last_page"]) == (2 * i, 2 * i + 1)
                for page in entry["pages"]:
                    assert hashlib.sha256(volume.read(page["member"])).hexdigest() == page["sha256"]
        assert not list(settings.data_dir.rglob("*.cbz"))
        assert not (folder / "1.cbz").exists() and not (folder / "2.cbz").exists()
        async with factory() as db:
            assert dest in await reserved_paths(db)
            assert set(await ownership.verified_sources(db, settings.data_dir)) == {1, 2}
            assert (await shelf(1, None, db))["details"][1]["transfers"][0]["single_copy"]
            response = await media(1, 1, "cbz", sha + ".cbz", None, db, settings)
            assert Path(response.path) == dest
            await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
        await worker.cycle(factory, settings, "build")
        assert archive.checksum(dest) == sha
        assert not list(settings.data_dir.rglob("*.cbz"))
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        await worker.cycle(factory, settings, "build")
        assert not dest.exists()
        assert not list(settings.data_dir.rglob("*.cbz"))
        async with factory() as db:
            for i in (1, 2):
                path = folder / f"{i}.cbz"
                assert_rebuilt(path, originals[i])
                f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
                assert f.file_size == path.stat().st_size and f.file_hash == archive.checksum(path)
                assert (await db.get(Issue, i)).status == IssueStatus.OWNED
                assert not await state(db, ownership.PREFIX + str(i))
        await set_mode(factory, "latest")
        await worker.cycle(factory, settings, "build")
        assert dest.exists() and not (folder / "1.cbz").exists()
        assert not list(settings.data_dir.rglob("*.cbz"))


@pytest.mark.parametrize("failure", ["missing", "corrupt"])
async def test_single_copy_lost_or_damaged_is_not_recreated_from_phantom_files(library, failure):
    from pullbox.services.tpb import automatic, maintenance
    from pullbox.services.tpb.scan_guard import reserved_paths

    factory, settings, _ = await online_setup(library)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        if failure == "missing":
            dest.unlink()
        else:
            dest.write_bytes(b"foreign")
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            assert not await ownership.verified_sources(db, settings.data_dir)
            assert failure in (await state(db, automatic.KEY))["status"].lower()
            assert dest in await reserved_paths(db)
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert not (settings.library_root / "1.cbz").exists()
        if failure == "corrupt":
            assert dest.read_bytes() == b"foreign"
        else:
            assert not dest.exists()


async def test_single_copy_rejects_invalid_mapping_before_first_retirement(library):
    from pullbox.services.tpb import transfer

    factory, settings, b = await online_setup(library)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        review = await transfer.preview(db, settings, 1, 1)
        await transfer.stage(db, settings, 1, 1, review["token"])
        build = await state(db, build_key(1, b))
        manifest = await state(db, build["manifest"])
        altered = json.loads(json.dumps(manifest))
        altered["issues"][1]["first_page"] = 1
        await put(db, build["manifest"], altered)
        await db.commit()
        with pytest.raises(ValueError, match="index"):
            await transfer.retire_sources(db, settings, review["token"])
        for i in (1, 2):
            assert (settings.library_root / f"{i}.cbz").is_file()
            assert await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == i))


async def test_single_copy_restart_during_disassembly(library, monkeypatch):
    from pullbox.services.tpb import maintenance, transfer

    class Interrupt(BaseException):
        pass

    factory, settings, _ = await online_setup(library)
    folder = settings.library_root
    originals = {i: (folder / f"{i}.cbz").read_bytes() for i in (1, 2)}
    reconstruct = transfer.recover_issue

    def stop_after_link(*args, **kwargs):
        path = reconstruct(*args, **kwargs)
        if path.name == "2.cbz":
            raise Interrupt
        return path

    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = folder.glob("TPB*.cbz")
        await set_mode(factory, "issues")
        with monkeypatch.context() as patch:
            patch.setattr(transfer, "recover_issue", stop_after_link)
            with pytest.raises(Interrupt):
                await worker.cycle(factory, settings, "build")
        assert dest.exists()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        assert not dest.exists()
        for i in (1, 2):
            assert_rebuilt(folder / f"{i}.cbz", originals[i])
        assert not list(settings.data_dir.rglob("*.cbz"))


async def test_single_copy_collision_never_removes_only_tpb(library):
    from pullbox.services.tpb import maintenance

    factory, settings, _ = await online_setup(library)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        sha = archive.checksum(dest)
        collision = settings.library_root / "2.cbz"
        collision.write_bytes(b"unrelated")
        await set_mode(factory, "legacy")
        await worker.cycle(factory, settings, "build")
        assert collision.read_bytes() == b"unrelated"
        assert archive.checksum(dest) == sha


async def test_single_copy_nonrecoverable_extras_keep_original(library):
    from pullbox.services.tpb import maintenance

    factory, settings, _ = await online_setup(library)
    source = settings.library_root / "1.cbz"
    with zipfile.ZipFile(source, "a") as cbz:
        cbz.writestr("bonus.txt", b"unmapped content")
    original = source.read_bytes()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            own = await state(db, ownership.PREFIX + "1")
            assert Path(own["original"]["path"]).read_bytes() == original
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert source.read_bytes() == original


async def test_single_copy_cover_arrives_before_delayed_publication(library):
    from pullbox.services.tpb import maintenance

    factory, settings, book_record = await online_setup(library)
    await worker.cycle(factory, settings, "build")
    (staged,) = settings.data_dir.rglob("*.cbz")
    async with factory() as db:
        art = covers.candidate(settings.data_dir / "tpb", image(12, 800), "Test")
        await put(db, edition_key(1, book_record), dict(art, staging="tpb"))
        await db.commit()
        await actions(
            1, Action(action="approve", revision=1, volume=1, file=art["file"]), None, db, REQUEST
        )
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        assert not staged.exists() and not list(settings.data_dir.rglob("*.cbz"))
        with zipfile.ZipFile(dest) as volume:
            assert volume.read("000001.png") == image(12, 800)


async def test_single_copy_private_then_visible_then_collected(library):
    from pullbox.services.tpb import maintenance

    factory, settings, _ = await online_setup(library, "tpbs", (101,))
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        assert len(list(settings.data_dir.rglob("*.cbz"))) == 1
        await set_mode(factory, "latest")
        await worker.cycle(factory, settings, "build")
        async with factory() as db:
            draft = Draft(books=[book(101), book(102).model_copy(update={"volume": 2})], revision=1)
            draft.token = (await boundaries(1, draft, None, db, settings, REQUEST))["token"]
            await boundaries(1, draft, None, db, settings, REQUEST)
        await worker.cycle(factory, settings, "build")
        assert len(list(settings.library_root.glob("TPB*.cbz"))) == 2
        assert not list(settings.data_dir.rglob("*.cbz"))


@pytest.mark.parametrize("collision", [False, True])
async def test_single_copy_cbt_restores_as_cbz_without_clobbering(library, collision):
    import tarfile

    from pullbox.services.tpb import maintenance

    factory, settings, _ = await online_setup(library)
    restored = settings.library_root / "1.cbz"
    source = restored.with_suffix(".cbt")
    original = restored.read_bytes()
    with zipfile.ZipFile(restored) as before, tarfile.open(source, "w") as archive_out:
        for name in before.namelist():
            content = before.read(name)
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive_out.addfile(info, io.BytesIO(content))
    restored.unlink()
    if collision:
        restored.write_bytes(b"unrelated")
    async with factory() as db:
        file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 1))
        file.file_path = str(source)
        file.file_name = source.name
        file.file_format = FileFormat.CBT
        file.file_size = source.stat().st_size
        await db.commit()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        if collision:
            assert restored.read_bytes() == b"unrelated"
            assert source.exists() and (settings.library_root / "2.cbz").exists()
            assert not list(settings.library_root.glob("TPB*.cbz"))
            return
        (dest,) = settings.library_root.glob("TPB*.cbz")
        assert not source.exists() and not restored.exists()
        assert not list(settings.data_dir.rglob("*.cb*"))
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert not dest.exists()
        assert_rebuilt(restored, original)
        async with factory() as db:
            file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 1))
            assert file.file_path == str(restored) and file.file_format == FileFormat.CBZ


@pytest.mark.parametrize("point", ["cleanup", "cover"])
async def test_single_copy_restart_after_publication(library, point, monkeypatch):
    from pullbox.services.tpb import maintenance, transfer

    class Interrupt(BaseException):
        pass

    factory, settings, b = await online_setup(library)
    folder = settings.library_root
    originals = {i: (folder / f"{i}.cbz").read_bytes() for i in (1, 2)}
    remove = transfer.remove_checked
    replace = transfer.replace_verified

    def cut_cleanup(path, sha):
        remove(path, sha)
        if path.is_relative_to(settings.data_dir):
            raise Interrupt

    def cut_cover(*args):
        replace(*args)
        raise Interrupt

    with maintenance.serving(settings), monkeypatch.context() as patch:
        if point == "cover":
            await worker.cycle(factory, settings, "build")
            async with factory() as db:
                art = covers.candidate(settings.data_dir / "tpb", image(30, 800), "Test")
                await put(db, edition_key(1, b), dict(art, staging="tpb"))
                await db.commit()
                await actions(
                    1,
                    Action(action="approve", revision=1, volume=1, file=art["file"]),
                    None,
                    db,
                    REQUEST,
                )
            patch.setattr(transfer, "replace_verified", cut_cover)
        else:
            patch.setattr(transfer, "remove_checked", cut_cleanup)
        with pytest.raises(Interrupt):
            await worker.cycle(factory, settings, "build")
        (dest,) = folder.glob("TPB*.cbz")
        assert not (folder / "1.cbz").exists() and not (folder / "2.cbz").exists()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        assert not list(settings.data_dir.rglob("*.cbz"))
        async with factory() as db:
            assert set(await ownership.verified_sources(db, settings.data_dir)) == {1, 2}
        if point == "cover":
            with zipfile.ZipFile(dest) as cbz:
                assert cbz.read("000001.png") == image(30, 800)
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert not dest.exists()
        for i in (1, 2):
            assert_rebuilt(folder / f"{i}.cbz", originals[i])



async def test_prepare_missing_tpb_issue_only(library):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues

    factory, settings = library
    async with factory() as db:
        b = await save(db, settings, book(101, 102))
        second = await db.get(Issue, b["issues"][1]["issue_id"])
        second.status = IssueStatus.SKIPPED
        file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == second.id))
        await db.delete(file)
        await db.commit()
        result = await prepare_issues(1, SearchSelection(revision=1, volume=1), None, db, REQUEST)
        assert [target["issue_id"] for target in result["targets"]] == [second.id]
        assert not result["targets"][0]["review"]
        assert (await db.get(Issue, b["issues"][0]["issue_id"])).status == IssueStatus.OWNED
        result = await prepare_issues(1, SearchSelection(revision=1, volume=1, positions=[0]), None, db, REQUEST)
        assert not result["targets"]
        second.manual_skip = True
        await db.commit()
        result = await prepare_issues(1, SearchSelection(revision=1, volume=1, positions=[1]), None, db, REQUEST)
        assert not result["targets"] and "Explicitly skipped" in result["notices"][0]


async def test_prepare_pending_tpb_reference_hydrates_exact_identity(library, monkeypatch):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues
    from pullbox.services.tpb import acquisition

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(999))

        async def resolve(db, sid, ref):
            assert sid == 1 and ref["comicvine_id"] == 999
            issue = Issue(series_id=1, comicvine_id=999, issue_number=9,
                          issue_type=IssueType.ISSUE, status=IssueStatus.SKIPPED)
            db.add(issue)
            await db.flush()
            return issue

        monkeypatch.setattr(acquisition, "resolve_pending", resolve)
        result = await prepare_issues(1, SearchSelection(revision=1, volume=1, positions=[0]), None, db, REQUEST)
        assert len(result["targets"]) == 1 and result["targets"][0]["review"]
        plan = await db.get(TPBPlan, 1)
        assert plan.books[0]["issues"][0]["comicvine_id"] == 999
        assert plan.books[0]["issues"][0]["issue_id"] == result["targets"][0]["issue_id"]


async def test_cross_series_tpb_single_copy_and_restoration(library, monkeypatch):
    from pullbox.services.tpb import maintenance, transfer

    factory, settings, b = await online_setup(library, ids=(101, 103, 102, 104))
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    folder = settings.library_root
    main = folder / "main"
    annual = folder / "annual"
    special = folder / "special"
    for directory in (main, annual, special):
        directory.mkdir()
    originals = {}
    async with factory() as db:
        for i, directory in ((1, main), (2, main), (3, annual), (4, special)):
            f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
            path = Path(f.file_path)
            dest = directory / path.name
            originals[i] = (dest, path.read_bytes())
            path.rename(dest)
            f.file_path = str(dest)
        await db.commit()
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = main.glob("TPB*.cbz")
        assert not list(annual.glob("TPB*.cbz")) and not list(special.glob("TPB*.cbz"))
        assert all(not path.exists() for path, _ in originals.values())
        async with factory() as db:
            data = await shelf(1, None, db)
            assert data["details"][1]["published"]
            tr = data["details"][1]["transfers"][0]
            row = await transfer.journal(db, tr["token"])
            assert row["review"]["destination_root_id"] == 1
            assert set(await ownership.verified_sources(db, settings.data_dir)) == {1, 2, 3, 4}
            for i in originals:
                assert (await db.get(Issue, i)).status == IssueStatus.OWNED
            with zipfile.ZipFile(dest) as z:
                assert [r["ref"]["issue_id"] for r in json.loads(z.read("Pullbox.json"))["issues"]] == [1, 3, 2, 4]
        await set_mode(factory, "issues")
        await worker.cycle(factory, settings, "build")
        assert not dest.exists()
        async with factory() as db:
            for i, (path, before) in originals.items():
                assert_rebuilt(path, before)
                f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
                assert f.file_path == str(path)
                assert (await db.get(Issue, i)).status == IssueStatus.OWNED
            assert not (await shelf(1, None, db))["details"][1]["published"]


async def test_cross_series_transfer_rejects_second_retirement(library):
    from pullbox.services.tpb import transfer

    factory, settings, b = await online_setup(library, ids=(101, 103))
    async with factory() as db:
        draft = Draft(books=[book(103, 104)], revision=0)
        # Distinct plan for the related series uses an overlapping issue.
        preview = await boundaries(2, draft, None, db, settings, REQUEST)
        draft.token = preview["token"]
        await boundaries(2, draft, None, db, settings, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        first = await transfer.preview(db, settings, 1, 1)
        await transfer.stage(db, settings, 1, 1, first["token"])
        with pytest.raises(ValueError, match="another published or pending TPB"):
            await transfer.preview(db, settings, 2, 1)
        assert (settings.library_root / "3.cbz").exists()


async def test_publication_wait_reason_is_scoped_to_series_and_volume(library):
    from pullbox.services.tpb import automatic

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(101, 102))
        await put(db, "settings", Preferences(enabled=True, in_place=True, mode="latest").model_dump())
        await db.commit()
    settings = settings.model_copy(update={"tpb_reader_root": None})
    async with factory() as db:
        assert not await automatic.queue(db, settings)
        data = await shelf(1, None, db)
        assert data["publication"]["volumes"] == {"1": "Assemble or rebuild this TPB first"}
        unrelated = await shelf(2, None, db)
        assert unrelated["publication"]["volumes"] == {}
        await actions(1, Action(action="assemble", revision=1, volume=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert await automatic.queue(db, settings)
        data = await shelf(1, None, db)
        assert data["publication"]["volumes"] == {}


async def test_referenced_tpb_requires_explicit_opt_in_and_restores_managed_cbzs(library):
    from pullbox.models.library import LibraryFileStorageMode
    from pullbox.services.tpb import series_transfer, transfer

    factory, settings, _ = await online_setup(library, ids=(101, 103))
    folder = settings.library_root
    originals = {i: (folder / f"{i}.cbz").read_bytes() for i in (1, 2, 3)}
    async with factory() as db:
        for i in (1, 2, 3):
            f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
            f.storage_mode = LibraryFileStorageMode.REFERENCED
        await db.commit()

    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        with pytest.raises(ValueError, match="Referenced"):
            await transfer.preview(db, settings, 1, 1)
        prefs = Preferences(enabled=True, in_place=True, mode="tpbs", replace_referenced=True)
        await put(db, "settings", prefs.model_dump())
        await db.commit()
        root = await db.get(LibraryRoot, 1)
        root.allow_managed_writes = False
        await db.commit()
        with pytest.raises(ValueError, match="read-only"):
            await transfer.preview(db, settings, 1, 1)
        root.allow_managed_writes = True
        await db.commit()
        (folder / "3.cbz").chmod(0o444)
        with pytest.raises(ValueError, match="Read-only"):
            await transfer.preview(db, settings, 1, 1)
        (folder / "3.cbz").chmod(0o644)
        review = await transfer.preview(db, settings, 1, 1)
        assert review["single_copy"]
        assert all(item["storage_mode"] == "referenced" for item in review["sources"])
        batch = await series_transfer.preview(db, settings, 1, "tpbs")
        assert not batch["blocked"] and not batch["waiting"]
        assert [a["action"] for a in batch["actions"]] == ["convert"]
        token = review["token"]
        await transfer.stage(db, settings, 1, 1, token)
        # Revoking permission before retirement must prevent any unlink.
        await put(db, "settings", prefs.model_copy(update={"replace_referenced": False}).model_dump())
        await db.commit()
        with pytest.raises(ValueError, match="Referenced"):
            await transfer.retire_sources(db, settings, token)
        for i, content in originals.items():
            assert (folder / f"{i}.cbz").read_bytes() == content
        await put(db, "settings", prefs.model_dump())
        await db.commit()
        assert (await transfer.retire_sources(db, settings, token))["phase"] == "retired"
        assert Path(review["destination"]).is_file()
        assert not (folder / "1.cbz").exists()
        assert not (folder / "3.cbz").exists()
        assert (folder / "2.cbz").read_bytes() == originals[2]
        assert set(await ownership.verified_sources(db, settings.data_dir)) == {1, 3}
        assert (await transfer.restore_sources(db, settings, token))["phase"] == "restored"
        assert not Path(review["destination"]).exists()
        for i in (1, 3):
            assert_rebuilt(folder / f"{i}.cbz", originals[i])
            f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
            assert f.storage_mode == LibraryFileStorageMode.MANAGED
        untouched = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 2))
        assert untouched.storage_mode == LibraryFileStorageMode.REFERENCED
        assert (folder / "2.cbz").read_bytes() == originals[2]


async def test_referenced_tpb_refuses_legacy_unindexed_build(library):
    from pullbox.models.library import LibraryFileStorageMode
    from pullbox.services.tpb import transfer

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(101, 102))
        f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == 1))
        f.storage_mode = LibraryFileStorageMode.REFERENCED
        await db.commit()
        await actions(1, Action(action="assemble", volume=1, revision=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    settings = settings.model_copy(update={"tpb_reader_root": None})
    async with factory() as db:
        await put(
            db, "settings",
            Preferences(enabled=True, in_place=True, mode="latest", replace_referenced=True).model_dump(),
        )
        await db.commit()
        with pytest.raises(ValueError, match="Rebuild"):
            await transfer.preview(db, settings, 1, 1)
        assert (settings.library_root / "1.cbz").exists()
        assert (settings.library_root / "2.cbz").exists()


def test_boundary_discovery_catalog_parsing():
    from pullbox.services.tpb import discovery_sources as src

    isbn = "9781799516101"
    html = f"""<h1>Absolute Superman Vol. 4: Get Brainiac</h1>
    <div>Author Jason Aaron</div><div>Paperback</div><div>DC Comics</div>
    <div>On sale May 04, 2027 | 152 Pages | {isbn}</div>
    <p>Collects Absolute Superman #22–26.</p>
    <script>Collects fake #1–900.</script>
    <a href='/book/?isbn=9781799508939'>Absolute Superman Vol. 3: The Neverending Begins</a>"""
    page = src.Page(html)
    p = src.parse_product(page, "Absolute Superman", "DC Comics", isbn, "https://prhcomics.com")
    assert p and p.volume == 4 and p.segments[0].numbers == (22, 23, 24, 25, 26)
    assert p.title == "Get Brainiac" and p.published.isoformat() == "2027-05-04"
    assert src.related_isbns(page, "Absolute Superman") == ["9781799508939"]
    assert src.parse_product(page, "Superman", "DC Comics", isbn, "") is None
    assert src.parse_product(src.Page(html.replace("Paperback", "Hardcover")),
                             "Absolute Superman", "DC Comics", isbn, "") is None
    assert src.parse_product(page, "Absolute Superman", "Marvel", isbn, "") is None
    assert src.parse_contents("Absolute Superman", "issues #7–14")[0].numbers == tuple(range(7, 15))
    assert src.parse_contents("Absolute Superman", "Absolute Superman #1–4 and Special #1")[1].series == "Special"
    assert not src.parse_contents("Absolute Superman", "material from Absolute Superman #1")
    assert not src.parse_contents("Absolute Superman", "Absolute Superman #1–4 and bonus material")
    assert not src.parse_contents("Absolute Superman", "Absolute Superman #1–4, #4")
    codes, matched = src.wiki_hints({"parse": {"title": "Absolute Superman", "text":
        f"<p>Ongoing comic book series. Publication date November 6, 2024.</p><p>ISBN {isbn}</p>"}},
        "Absolute Superman", 2024)
    assert matched and codes == [isbn]
    assert not src.wiki_hints({"parse": {"title": "Superman", "text": "comic book 2024"}},
                              "Absolute Superman", 2024)[1]


def test_boundary_discovery_scheduler():
    from pullbox.services.tpb.discovery import select_target

    rows = [(1, True), (2, True), (3, False)]
    status = {1: {"next": 100}, 3: {"phase": "queued", "manual": True}}
    assert select_target(rows, status, False, 0) == 3
    del status[3]
    assert select_target(rows, status, False, 0) is None
    assert select_target(rows, status, True, 99) == 2
    status[2] = {"next": 100}
    assert select_target(rows, status, True, 99) is None
    assert select_target(rows, status, True, 100) == 1
    status[1] = {"phase": "running", "manual": False}
    assert select_target(rows, status, False, 100) is None


async def test_auto_discovery_pending_issues_and_preserves_existing(library):
    from datetime import date

    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    product = src.Product(2, "Future", "9781799507529", "DC Comics", date(2027, 5, 4),
                          "Series 1 #2–4", (src.Segment("Series 1", (2, 3, 4)),),
                          "https://prhcomics.com/book/?isbn=9781799507529")
    async with factory() as db:
        original = await save(db, settings, book(101))
        series = await db.get(Series, 1)
        report = await discovery.apply(db, 1, series, "DC Comics",
            src.SearchResult([product], True, [], True), {1}, {}, settings.data_dir)
        await put(db, discovery.key(1), report)
        await db.commit()
        assert report["added"] == 1
        data = await shelf(1, None, db)
        assert data["books"][0] == original
        assert data["books"][1]["confidence"] == "verified"
        assert [r["issue_id"] for r in data["books"][1]["issues"]] == [2, None, None]
        assert not data["details"][2]["eligible"]
        assert data["discovery"]["added"] == 1
        # A later solicitation that changes boundaries must never replace the book.
        changed = src.Product(2, "Future", product.isbn, product.publisher, product.published,
                              "Series 1 #2–5", (src.Segment("Series 1", (2, 3, 4, 5)),), product.source)
        report2 = await discovery.apply(db, 1, series, "DC Comics",
            src.SearchResult([changed], True, [], True), {1, 2}, report, settings.data_dir)
        assert report2["added"] == 0 and "differs" in report2["proposals"][0]["message"]
        await db.commit()
        for number, issue_id in [(3, 6), (4, 7)]:
            db.add(Issue(id=issue_id, series_id=1, issue_type=IssueType.ISSUE,
                         issue_number=float(number), comicvine_id=100+issue_id,
                         status=IssueStatus.OWNED))
            path = settings.library_root / f"{issue_id}.cbz"
            path.write_bytes((settings.library_root / "2.cbz").read_bytes())
            await db.flush()
            db.add(LibraryFile(issue_id=issue_id, file_name=path.name, file_path=str(path),
                file_size=path.stat().st_size, file_modified_at=datetime.now(UTC),
                file_format=FileFormat.CBZ, library_root_id=1))
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        data = await shelf(1, None, db)
        assert data["books"][0] == original
        assert data["details"][2]["eligible"]
        assert not data["details"][2]["build"].get("file")  # Manual assembly remains optional.
        # Deliberately removed discovered books must not reappear in background.
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        plan.books = [original]
        await db.commit()
        series = await db.get(Series, 1)
        removed = await discovery.apply(db, 1, series, "DC Comics",
            src.SearchResult([product], True, [], True), {1}, report, settings.data_dir)
        assert removed["added"] == 0
        # Explicitly clicking Discover TPBs now is a request to reconstruct
        # missing boundaries, unlike the automatic discovery above.
        await put(db, discovery.key(1), removed)
        queued = await discovery.enqueue(db, 1)
        restored = await discovery.apply(db, 1, series, "DC Comics",
            src.SearchResult([product], True, [], True), {1}, queued, settings.data_dir)
        assert restored["added"] == 1
        assert restored["seen"] == [1, 2]
        assert product.isbn in restored["known_isbns"]
        await db.commit()
        data = await shelf(1, None, db)
        assert data["books"][0] == original
        assert len(data["books"]) == 2
        # A manual rescan must not resurrect a boundary deleted *during*
        # the scan (initial contains volume 2, but the current map does not).
        plan.books = [original]
        await db.commit()
        concurrent = await discovery.apply(db, 1, series, "DC Comics",
            src.SearchResult([product], True, [], True), {1, 2},
            {**restored, "manual": True}, settings.data_dir)
        assert concurrent["added"] == 0


async def test_discovery_remembers_isbns_when_boundaries_are_cleared(library):
    from pullbox.services.tpb import discovery

    factory, settings = library
    async with factory() as db:
        original = Book(volume=1, title="First", isbn="9781799505556",
                        issues=[{"issue_id": 1}])
        preview = await boundaries(1, Draft(books=[original]), None, db, settings, REQUEST)
        await boundaries(1, Draft(books=[original], token=preview["token"]), None, db, settings, REQUEST)
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        revision = plan.revision
        preview = await boundaries(1, Draft(revision=revision, books=[]), None, db, settings, REQUEST)
        await boundaries(1, Draft(revision=revision, books=[], token=preview["token"]), None, db, settings, REQUEST)
        queued = await discovery.enqueue(db, 1)
        assert queued["seen"] == [1]
        assert discovery.known_isbns([], queued) == ["9781799505556"]
        assert not plan.books


async def test_discovery_green_lantern_without_imported_map(monkeypatch):
    """Publisher listings with missing punctuation and an untitled future TPB.
    Related titles may expose only the hardcover, which links to the paperback.
    """
    import json

    from pullbox.services.tpb import discovery_sources as src

    series = "Absolute Green Lantern"
    editions = [
        ("9781799505556", 1, ": Without Fear", "Absolute Green Lantern #1-6.", 2025),
        ("9781799508410", 2, ": Sojourner", "issues #7–12", 2026),
        ("9781799509967", 3, ": Anomalies", "Absolute Green Lantern #13–17.", 2026),
        ("9781799515982", 4, "", "Absolute Green Lantern #18-24.", 2027),
    ]
    hardcover = "9781799515999"
    pages = {}
    for code, volume, subtitle, contents, year in editions:
        pages[code] = f"""<h1>{series} Vol. {volume}{subtitle}</h1><div>Paperback</div>
            <div>DC Comics</div><div>On sale Jun 01, {year} | 176 Pages | {code}</div>
            <p>Synopsis.<br>Collects <i>{contents}</i><br>Author biography.</p>
            <a href='/book/?isbn={hardcover}'>{series} Vol. 4</a>"""
    pages[hardcover] = pages[editions[-1][0]].replace("Paperback", "Hardcover").replace(
        editions[-1][0], hardcover) + f"<a href='/book/?isbn={editions[-1][0]}'>{series} Vol. 4</a>"

    async def read(_client, url):
        if "www.googleapis.com" in url:
            return '{"totalItems":0}'
        if "comics.org/" in url:
            return "<p>No matching index</p>"
        if "/w/api.php" in url:
            return json.dumps({"parse": {"title": series, "text":
                "<p>Comic book. Publication date April 2025</p><h2>Collected editions</h2>" +
                " ".join(e[0] for e in editions[:3])}})
        if "openlibrary.org" in url:
            return '{"docs":[]}'
        if "prhcomics.com/" in url and "isbn=" not in url:
            return ""
        if "isbn=" in url:
            return pages[url.split("isbn=")[-1]]
        raise AssertionError(url)

    monkeypatch.setattr(src, "read", read)
    result = await src.search(series, "DC Comics", 2025, [])
    unique = {p.volume: p for p in result.products}
    assert result.run_identified
    assert sorted(unique) == [1, 2, 3, 4]
    assert [p.segments[0].numbers for p in sorted(unique.values(), key=lambda p: p.volume)] == [
        tuple(range(1, 7)), tuple(range(7, 13)), tuple(range(13, 18)), tuple(range(18, 25))]
    assert unique[4].title == "Absolute Green Lantern Vol. 4"
    assert unique[4].isbn == editions[-1][0]
    assert hardcover not in {p.isbn for p in result.products}


async def test_discovery_falls_back_to_exact_wiki_table_when_catalogs_blocked(monkeypatch):
    import json

    import httpx

    from pullbox.services.tpb import discovery_sources as src

    # Real-world shape: common columns span the HC and paperback rows.
    series = "Absolute Green Lantern"
    html = """<p>DC Comics comic book. Publication date April 2, 2025</p>
        <h2>Collected editions</h2><table><tr><th>#</th><th>Title</th>
        <th>Material collected</th><th>Format</th><th>Pages</th><th>Released</th>
        <th>ISBN</th></tr>
        <tr><td rowspan="2">1</td><td rowspan="2">Without Fear</td>
        <td rowspan="2"><i>Absolute Green Lantern</i> #1–6</td>
        <td>HC</td><td rowspan="2">176</td><td rowspan="2">December 9, 2025</td>
        <td>978-1799505549</td></tr><tr><td>TPB</td><td>978-1799505556<sup>[1]</sup></td></tr>
        <tr><td rowspan="2">2</td><td rowspan="2">Sojourner</td>
        <td rowspan="2">Absolute Green Lantern #7–12</td><td>HC</td>
        <td rowspan="2">176</td><td rowspan="2">June 9, 2026</td><td>978-1799508403</td></tr>
        <tr><td>TPB</td><td>978-1799508410</td></tr>
        <tr><td>4</td><td>Future collection</td><td>Absolute Green Lantern #18–24</td>
        <td>TPB</td><td>176</td><td>June 1, 2027</td><td>978-1799515982</td></tr>
        <tr><td>5</td><td>Uncertain collection</td><td>Material from Absolute Green Lantern #25</td>
        <td>TPB</td><td>176</td><td>June 1, 2028</td><td>978-1799509967</td></tr>
        </table>"""
    obj = {"parse": {"title": series, "text": html}}
    products = src.wiki_products(obj, series, "DC Comics", 2025)
    assert [(p.volume, p.isbn) for p in products] == [
        (1, "9781799505556"), (2, "9781799508410"), (4, "9781799515982")]
    assert not src.wiki_products(obj, series, "Marvel", 2025)
    assert not src.wiki_products(obj, series, "DC Comics", 2024)
    assert all(not p.official and not p.cover for p in products)

    async def read(_client, url):
        if "www.googleapis.com" in url:
            return '{"totalItems":0}'
        if "comics.org/" in url:
            return "<p>No matching index</p>"
        if "/w/api.php" in url:
            return json.dumps(obj)
        if "openlibrary.org" in url:
            return '{"docs":[]}'
        request = httpx.Request("GET", url)
        response = httpx.Response(403, request=request)
        response.raise_for_status()

    monkeypatch.setattr(src, "read", read)
    result = await src.search(series, "DC Comics", 2025, [])
    assert result.run_identified and result.succeeded
    assert {p.volume for p in result.products} == {1, 2, 4}
    assert all(not p.official for p in result.products)
    assert any("HTTP 403" in n for n in result.notices)
    assert any("review-only" in n for n in result.notices)



def test_discovery_anchors_to_actual_product_heading():
    from pullbox.services.tpb import discovery_sources as src

    title = "Absolute Green Lantern Vol. 1: Without Fear"
    code = "9781799505556"
    # Reproduces the observed flattened header from the live user container,
    # including dual-currency price and a long navigation before the true H1.
    html = f"""<html><head><title>{title} | PRH Comics</title></head>
        <body><nav>{title} {'Menu ' * 500}</nav><h1>{title}</h1>
        <div>Part of Absolute Universe</div><div>Author Al Ewing</div>
        <div>Illustrated by Jahnoy Lindsay Add to Pull List Added to Pull List</div>
        <div>Paperback $ 17.99 US | $ 23.99 CAN DC Comics
        6.58"W x 10.2"H x 0.3"D (16.7 x 25.9 x 0.8 cm) |
        10 oz (272 g) | 44 per carton On sale Dec 09, 2025 | 176 Pages | {code}</div>
        <div>Rated T+ FOC Sep 8, 2025 | Catalog August 2025 Sales rights: World</div>
        <div>About Creators Rights</div><p>Collects <i>Absolute Green Lantern</i> #1-6.</p>
        </body></html>"""
    page = src.Page(html)
    result = src.parse_product(page, "Absolute Green Lantern", "DC Comics", code,
                               "https://prhcomics.com/book/?isbn=" + code)
    assert result and result.title == "Without Fear" and result.official
    assert result.segments[0].numbers == tuple(range(1, 7))
    assert not src.parse_product(src.Page(html.replace("Paperback", "Hardcover")), 
                                 "Absolute Green Lantern", "DC Comics", code, "")



async def test_discovery_community_fallback_cannot_assemble_without_review(library):
    from datetime import date

    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    p = src.Product(1, "Candidate", "9781799505556", "DC Comics", date(2027, 1, 1),
                    "Series 1 #1", (src.Segment("Series 1", (1,)),),
                    "https://en.wikipedia.org/wiki/Series_1", official=False)
    async with factory() as db:
        series = await db.get(Series, 1)
        report = await discovery.apply(db, 1, series, "DC Comics",
            src.SearchResult([p], True, [], True), set(), {}, settings.data_dir)
        await db.commit()
        assert report["added"] == 0
        assert report["proposals"][0]["book"]["confidence"] == "estimated"
        await put(db, discovery.key(1), report)
        await db.commit()
        data = await shelf(1, None, db)
        assert not data["books"]
        assert len(data["discovery"]["proposals"]) == 1


async def test_discovery_generic_batman_title_prioritizes_publisher_search(monkeypatch):
    """A short title yields unrelated ISBNs; the first issue's writer disambiguates."""
    import json
    from urllib.parse import parse_qs, urlsplit

    import httpx

    from pullbox.services.tpb import discovery_sources as src

    editions = [
        ("9781799516019", "9781799516002", 3, "The Assassination of Bruce Wayne",
         "Batman #15-19 and Batman 2026 Annual #1", 2027),
        ("9781799509882", "9781799509899", 2, "Blood and Money", "Batman #7-12", 2026),
        ("9781799506225", "9781799506232", 1, "Daylight", "Batman #1-6", 2026),
    ]
    pages = {}
    direct = []
    old_code = "9781799500674"
    for hc, pb, number, title, contents, year in editions:
        name = f"Batman Vol. {number}: {title}"
        direct.append(f"<a href='/book/?isbn={hc}'>{name}</a>")
        for code, other, fmt in [(hc, pb, "Hardcover"), (pb, hc, "Paperback")]:
            pages[code] = f"""<h1>{name}</h1><div>Author Matt Fraction</div>
                <div>Illustrated by Jorge Jiménez</div><div>{fmt} $19.99 DC Comics</div>
                <div>On sale Jun 02, {year} | 192 Pages | {code}</div>
                <p>This volume collects {contents}.</p>
                <a href='/book/?isbn={other}'>{name}</a>
                <a href='/book/?isbn={old_code}'>Batman Vol. 4: Dark Prisons</a>"""
    pages[old_code] = f"""<h1>Batman Vol. 4: Dark Prisons</h1>
        <div>Author Chip Zdarsky</div><div>Paperback DC Comics</div>
        <div>On sale Mar 04, 2025 | 192 Pages | {old_code}</div>
        <p>Collects Batman #139-144.</p>"""
    missing = "9781799505556"
    checked = []
    async def read(_client, url):
        if "www.googleapis.com" in url:
            return '{"totalItems":0}'
        if "comics.org/" in url:
            return "<p>No matching index</p>"
        u = urlsplit(url)
        if u.netloc == "en.wikipedia.org":
            if "/w/api.php" in url:
                return json.dumps({"parse": {"title": "Batman", "text":
                    f"<p>Fictional character in comic books. ISBN {missing}</p>"}})
            return "<h1>Batman</h1><p>Fictional character</p>"
        if u.netloc == "openlibrary.org":
            return json.dumps({"docs": [{"title": "Batman Vol. 1", "isbn": [missing]}]})
        q = parse_qs(u.query)
        if u.path == "/" and not q:
            return "<input type='hidden' name='_wpnonce-search' value='public-form-nonce'>"
        if "s" in q:
            assert q["s"] in (["Batman Matt Fraction"], ["Batman"])
            assert q["_wpnonce-search"] == ["public-form-nonce"]
            return "".join(direct)
        code = q["isbn"][0]
        checked.append(code)
        if code == missing:
            httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()
        return pages[code]

    monkeypatch.setattr(src, "read", read)
    result = await src.search("Batman", "DC Comics", 2025, [], ("Matt Fraction",))
    matches = {p.volume: p for p in result.products if src.author_matches(p.author, result.writers)}
    assert sorted(matches) == [1, 2, 3]
    assert matches[1].isbn == "9781799506232"
    assert matches[2].segments[0].numbers == tuple(range(7, 13))
    assert matches[3].segments[1] == src.Segment("Batman 2026 Annual", (1,))
    assert checked.index("9781799506232") < checked.index(missing)
    assert not any("HTTP 404" in n for n in result.notices)
    assert not result.run_identified  # Generic Wikipedia page is not evidence.
    assert not src.author_matches("Chip Zdarsky", result.writers)
    assert not src.trade_title("Batman", "Batman Vol. 1: Daylight Direct Market Exclusive Edition")


def test_komga_issue_metadata_matching_and_locks(tmp_path):
    from pullbox.services.tpb import komga_metadata as repair

    source = tmp_path / "Batman - 007.cbz"
    source.write_bytes(b"archive")
    identity = repair.local_identity(source, tmp_path)
    assert identity and identity["size"] == 7
    assert repair.remote_path("file:/data/Batman%20-%20007.cbz") == Path("/data/Batman - 007.cbz")
    with pytest.raises(ValueError):
        repair.remote_path("file:/data/%2e%2e/other.cbz")
    target = {"path": source.name, "identity": identity, "expected": {
        "number": "7", "numberSort": 7.0, "title": "Kill Switch",
    }}
    book = {"id": "book", "sizeBytes": 7, "metadata": {
        "number": "1", "numberSort": 1.0, "title": "Original manual title", "titleLock": True,
    }}
    actions, missing, conflicts = repair.actions_for([target], {source.name: book}, manual=False)
    assert not missing and conflicts == 1
    assert actions[0]["patch"] == {
        "number": "7", "numberLock": True, "numberSort": 7.0, "numberSortLock": True,
    }
    actions, _, _ = repair.actions_for([target], {source.name: book}, manual=True)
    assert actions[0]["patch"]["title"] == "Kill Switch"
    assert actions[0]["patch"]["titleLock"] is True
    actions, missing, _ = repair.actions_for([target], {source.name: {**book, "sizeBytes": 8}}, manual=True)
    assert not actions and missing == 1
    assert source.read_bytes() == b"archive"


async def test_komga_repair_uses_owned_individuals_only(library):
    from pullbox.services.tpb import komga_metadata as repair

    factory, settings = library
    async with factory() as db:
        items = await repair.candidates(db, settings, 1)
        assert [i["issue_id"] for i in items] == [1, 2]
        items = await repair.candidates(db, settings, None)
        assert {i["issue_id"] for i in items} == {1, 2, 3, 4}
        issue = await db.get(Issue, 1)
        issue.title = "Correct title"
        issue.issue_type = IssueType.TPB
        await db.flush()
        assert [i["issue_id"] for i in await repair.candidates(db, settings, 1)] == [2]


async def test_komga_repair_rechecks_file_and_updates_only_metadata(tmp_path):
    import httpx

    from pullbox.services.tpb import komga_metadata as repair

    path = tmp_path / "issue 7.cbz"
    path.write_bytes(b"unchanged")
    identity = repair.local_identity(path, tmp_path)
    item = {"path": path.name, "identity": identity, "expected": {
        "number": "7", "numberSort": 7.0, "title": "Kill Switch",
    }}
    metadata = {"number": "1", "numberSort": 1.0, "title": "issue 7.cbz"}
    book = {"id": "b", "url": "file:/data/issue%207.cbz",
            "libraryId": "abc", "deleted": False, "sizeBytes": 9, "metadata": metadata}
    actions, _, _ = repair.actions_for([item], {path.name: book}, manual=True)
    assert len(actions) == 1
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=book)
        assert request.method == "PATCH"
        assert json.loads(request.content) == actions[0]["patch"]
        metadata.update(actions[0]["patch"])
        return httpx.Response(204)

    settings = SimpleNamespace(library_root=tmp_path, tpb_komga_library="abc")
    async with httpx.AsyncClient(base_url="https://komga.test/", transport=httpx.MockTransport(handler)) as client:
        assert await repair.apply_action(client, settings, Path("/data"), actions[0], item) == "done"
        assert await repair.apply_action(client, settings, Path("/data"), actions[0], item) == "done"
        book["deleted"] = True
        assert await repair.apply_action(client, settings, Path("/data"), actions[0], item) == "skipped"
    assert [method for method, _ in calls].count("PATCH") == 1
    assert path.read_bytes() == b"unchanged"



async def test_discovered_annual_is_retained_until_exact_catalogue_match(library):
    from datetime import date

    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.maps import Ref, catalog, hydrate_pending, resolve

    factory, settings = library
    annual = "Series 1 2026 Annual"
    contents = f"Series 1 #1–2 and {annual} #1"
    product = src.Product(3, "Season", "9781799508953", "DC Comics", date(2026, 10, 27),
                          contents, src.parse_contents("Series 1", contents),
                          "https://prhcomics.com/book/?isbn=9781799508953")
    async with factory() as db:
        report = await discovery.apply(db, 1, await db.get(Series, 1), "DC Comics",
            src.SearchResult([product], True, [], True), set(), {}, settings.data_dir)
        assert report["added"] == 1 and annual in " ".join(report["notices"])
        await put(db, discovery.key(1), report)
        await db.commit()
        data = await shelf(1, None, db)
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        b = data["books"][0]
        assert len(b["issues"]) == 3
        assert [r["issue_id"] for r in b["issues"]] == [1, 2, None]
        assert b["issues"][2]["series_name"] == annual
        assert "series_name" not in b["issues"][0]  # Existing archive hashes unchanged.
        assert annual in " ".join(data["details"][3]["blockers"])
        assert not data["details"][3]["eligible"]
        assert resolve(Draft(books=[Book.model_validate(b)]), 1, data["items"]) == [b]
        # Same title in the wrong year must not bind; no duplicate #1 from the parent.
        db.add(Series(id=3, title="Series 1 Annual", sort_title="annual", year_start=2025))
        db.add(Series(id=4, title="Series 1 Annual", sort_title="annual", year_start=2026))
        db.add(Series(id=5, title="Series 1 Annual", sort_title="annual", year_start=2026))
        await db.flush()
        db.add(Issue(id=6, series_id=4, issue_type=IssueType.ANNUAL,
                     issue_number=1.0, comicvine_id=106, status=IssueStatus.WANTED))
        await db.commit()
        refs = [Ref(**r) for r in b["issues"]]
        items = await catalog(db, 1, refs, data_dir=settings.data_dir)
        assert hydrate_pending(plan.books, 1, items) == plan.books
        # Even the duplicate run without issues must prevent automatic matching.
        await db.delete(await db.get(Series, 5))
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        data = await shelf(1, None, db)
        b = data["books"][0]
        assert [r["issue_id"] for r in b["issues"]] == [1, 2, 6]
        assert data["discovery"]["phase"] == "completed"
        assert not data["discovery"]["notices"]
        assert not data["details"][3]["eligible"]  # Annual is still wanted.
        path = settings.library_root / "6.cbz"
        path.write_bytes((settings.library_root / "1.cbz").read_bytes())
        (await db.get(Issue, 6)).status = IssueStatus.OWNED
        db.add(LibraryFile(issue_id=6, file_name=path.name, file_path=str(path),
            file_size=path.stat().st_size, file_modified_at=datetime.now(UTC),
            file_format=FileFormat.CBZ, library_root_id=1))
        await db.commit()
        data = await shelf(1, None, db)
        assert data["details"][3]["eligible"]


@pytest.mark.parametrize("ambiguous", [False, True])
async def test_prepare_named_annual_from_live_catalogue(library, monkeypatch, ambiguous):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues
    from pullbox.providers.base import IssueSummary, SeriesMetadata, SeriesSearchResult
    from pullbox.services.metadata_service import MetadataService

    factory, settings = library
    candidates = [
        SeriesSearchResult("501", "Series 1 Annual", 2025, None, 1, None, None, None),
        SeriesSearchResult("502", "Series 1 Annual", 2026, None, 1, None, None, None),
        SeriesSearchResult("503", "Series 1", 2026, None, 1, None, None, None),
    ]
    if ambiguous:
        candidates.append(
            SeriesSearchResult("504", "Series 1 Annual", 2026, None, 1, None, None, None)
        )

    class Provider:
        async def search_series_globally(self, title, **kwargs):
            assert "annual" in title.lower()
            assert kwargs["suppress_errors"] is False
            return candidates, len(candidates)

        async def get_series(self, cv):
            assert cv == "502"
            return SeriesMetadata(cv, "Series 1 Annual", None, 2026, None, None,
                                  None, None, None, 1, None)

        async def get_issues_for_series(self, cv):
            assert cv == "502"
            return [IssueSummary("702", 1.0, "Annual", "2026-01-01", None, "annual", "1")]

    async def build(_db):
        return MetadataService(Provider(), settings.data_dir / "covers")

    monkeypatch.setattr("pullbox.composition.services.build_metadata_service", build)
    async with factory() as db:
        b = Book(volume=3, title="Season", issues=[
            {"comicvine_id": 101}, {"series_name": "Series 1 2026 Annual", "number": "1"},
        ])
        await save(db, settings, b)
        result = await prepare_issues(
            1, SearchSelection(revision=1, volume=3, positions=[1]), None, db, REQUEST
        )
        plan = await db.get(TPBPlan, 1)
        if ambiguous:
            assert not result["targets"]
            assert "Multiple matching series" in result["notices"][0]
            assert plan.books[0]["issues"][1]["issue_id"] is None
        else:
            assert not result["notices"], result["notices"]
            target, = result["targets"]
            assert target["review"] and target["number"] == "1" and target["issue_id"] != 1
            issue = await db.get(Issue, target["issue_id"])
            assert issue.comicvine_id == 702 and issue.issue_type == IssueType.ANNUAL
            series = await db.get(Series, issue.series_id)
            assert series.comicvine_id == 502 and not series.monitored
            assert plan.books[0]["issues"][1]["issue_id"] == issue.id
            assert plan.books[0]["issues"][0]["issue_id"] == 1


async def test_discovery_dc_fallback_for_incomplete_superman_catalog(monkeypatch):
    """The ISBN and paperback are verified by PRH; DC supplies the missing issues."""
    import json

    from pullbox.services.tpb import discovery_sources as src

    isbn = "9781799501817"
    title = "Superman Vol. 4: Rise of the Superwoman"
    prh_url = f"https://prhcomics.com/book/?isbn={isbn}"
    dc_url = "https://www.dc.com/graphic-novels/superman-2023/superman-vol-4-rise-of-the-superwoman"
    prh = f"""<h1>{title}</h1><div>Author Joshua Williamson</div>
        <div>Illustrated by Dan Mora</div><div>Paperback $19.99 DC Comics</div>
        <div>On sale May 27, 2025 | 192 Pages | {isbn}</div>
        <p>A synopsis without any explicit issue numbers.</p>"""
    dc = f"""<h1>{title.upper()}</h1><p>Collects Superman #19-24 and Superwoman Special #1.</p>
        <h3>SPECS</h3><div>Series:</div><div>SUPERMAN 2023</div>
        <div>U.S. Price:</div><div>19.99</div>
        <div>On Sale Date:</div><div>Tuesday, May 27th, 2025</div>
        <div>Page Count:</div><div>179</div>
        <h2>MORE FROM THIS SERIES</h2><p>Collects Superman #101-150.</p>"""

    candidate = src.parse_product(src.Page(prh), "Superman", "DC Comics", isbn, prh_url)
    assert candidate and not candidate.content and not candidate.segments
    assert src.dc_product_url("Superman", 2023, candidate) == dc_url
    verified = src.parse_dc_contents(src.Page(dc), "Superman", 2023, candidate, dc_url)
    assert verified and verified.run_confirmed and verified.official
    assert verified.segments == (src.Segment("Superman", tuple(range(19, 25))),
                                 src.Segment("Superwoman Special", (1,)))
    assert prh_url in verified.source and dc_url in verified.source
    for wrong_html in [dc.replace("SUPERMAN 2023", "SUPERMAN 2016"),
                       dc.replace("27th", "20th"),
                       dc.replace("RISE OF THE SUPERWOMAN", "OTHER TITLE"),
                       dc.replace("and Superwoman Special #1", "and bonus material")]:
        assert src.parse_dc_contents(src.Page(wrong_html), "Superman", 2023,
                                     candidate, dc_url) is None

    calls = []
    async def read(_client, url):
        if "www.googleapis.com" in url:
            return '{"totalItems":0}'
        if "comics.org/" in url:
            return "<p>No matching index</p>"
        calls.append(url)
        if "en.wikipedia.org" in url:
            raise ValueError("Unavailable")
        if "openlibrary.org" in url:
            return json.dumps({"docs": []})
        if url == "https://prhcomics.com/":
            return ""
        if url.startswith("https://prhcomics.com/?"):
            return f"<a href='/book/?isbn={isbn}'>{title}</a>"
        if url == dc_url:
            return dc
        if url.endswith("isbn=" + isbn):
            return prh
        raise AssertionError(url)

    monkeypatch.setattr(src, "read", read)
    result = await src.search("Superman", "DC Comics", 2023, [], ("Joshua Williamson",))
    product, = result.products
    assert product == verified
    assert calls.count(dc_url) == 1
    assert src.prefer_complete([candidate, verified]) == [verified]
    # An explicit but partial statement must still reach the conflict review.
    from dataclasses import replace
    partial = replace(candidate, content="material from Superman #19")
    assert src.prefer_complete([partial, verified]) == [partial, verified]


def test_discovery_current_report_reconciles_legacy_warnings():
    from pullbox.services.tpb.discovery import public_report

    annual = {
        "series_name": "Series 1 2026 Annual",
        "number": "1",
        "issue_id": None,
        "comicvine_id": None,
        "series_id": None,
    }
    pending = {"volume": 3, "confidence": "verified", "issues": [annual]}
    message = (
        "TPB 3: Series 1 2026 Annual #1 awaiting exact catalogue match; "
        "add the series or assign the issue in Boundaries"
    )
    report = {
        "phase": "attention",
        "status": "1 new TPB(s) discovered",
        "notices": [
            message,
            "Wikipedia article fallback unavailable",
            "Catalog search time limit reached",
        ],
    }
    current = public_report(report, 1, [pending], {})
    assert current["phase"] == "attention" and current["notices"] == [message]
    assert len(current["diagnostics"]) == 2
    resolved = {
        **pending,
        "issues": [{"series_id": 5, "number": "1", "issue_id": 8, "comicvine_id": 108}],
    }
    current = public_report(report, 1, [resolved], {})
    assert current["phase"] == "partial" and not current["notices"]
    assert len(current["diagnostics"]) == 2
    assert public_report({**report, "phase": "failed"}, 1, [resolved], {})["phase"] == "failed"


async def test_discovery_printed_superman_errata_are_review_only(library):
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start = "Superman", 2023
        refs = [{"series_id": 1, "number": str(n)} for n in range(16, 22)]
        b = Book(
            volume=3,
            title="The Dark Path",
            isbn="9781779528537",
            publisher="DC Comics",
            confidence="estimated",
            issues=refs,
        )
        original = await boundaries(1, Draft(books=[b]), None, db, settings, REQUEST)
        await boundaries(1, Draft(books=[b], token=original["token"]), None, db, settings, REQUEST)
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        before = list(plan.books)
        from pullbox.services.tpb.catalog_scan import read_index

        # No series-specific data ships with the engine. Exercise the actual
        # ISBN lookup parser with publication records, including a disagreement.
        printed = []
        for volume, title, code, line in [
            (
                3,
                "The Dark Path",
                "9781779528537",
                "Superman (DC, 2023 series) #16-18 and Knight Terrors: Superman (DC, 2023 series) #1-2",
            ),
            (
                4,
                "Rise of the Superwoman",
                "9781799501817",
                "Superman (DC, 2023 series) #19-23 and Superwoman Special (DC, 2025 series) #1",
            ),
        ]:
            product = src.Product(
                volume,
                title,
                code,
                "DC Comics",
                datetime(2025, 1, 1).date(),
                "",
                (),
                "https://prhcomics.com/",
            )
            page = src.Page(
                f"<h1>{title}</h1><p>Volume: {volume}</p><p>ISBN: {code}</p><p>Collects {line}.</p>"
            )
            index = read_index(page, product, series.title, 2023, "https://www.comics.org/")
            assert index
            printed.append(index)
        report = await discovery.apply(
            db,
            1,
            series,
            "DC Comics",
            src.SearchResult(printed, False, [], True),
            {3},
            {},
            settings.data_dir,
        )
        assert [entry["book"]["volume"] for entry in report["proposals"]] == [3, 4]
        assert report["added"] == 0 and plan.books == before
        await put(db, discovery.key(1), report)
        await db.commit()
        data = await shelf(1, None, db)
        assert data["discovery"]["phase"] == "completed"
        proposals = data["discovery"]["proposals"]
        assert proposals[1]["conflicts"] == ["TPB 3: Issue #19, Issue #20, Issue #21"]
        assert [r["number"] for r in proposals[1]["book"]["issues"] if r.get("series_id") == 1] == [
            "19",
            "20",
            "21",
            "22",
            "23",
        ]
        plan.books = [entry["book"] for entry in proposals]
        await db.commit()
        data = await shelf(1, None, db)
        assert not data["discovery"]["proposals"]
        # Missing crossover issues are still actionable; overlap is resolved.
        assert not any("overlaps" in n for n in data["discovery"]["notices"])
        assert any("Knight Terrors" in n for n in data["discovery"]["notices"])
    assert not read_index(page, product, "Superman", 2016, "https://www.comics.org/")
    assert not read_index(page, product, "Absolute Superman", 2023, "https://www.comics.org/")


async def test_discovery_prioritizes_known_isbns_over_related_noise(monkeypatch):
    import json

    from pullbox.services.tpb import discovery_sources as src

    series = "Absolute Green Lantern"
    known = ["9781799505556", "9781799508410", "9781799509967"]
    noisy = "9781799515982"
    checked = []
    pages = {
        code: f"<h1>{series} Vol. {i}</h1><div>Paperback DC Comics</div>"
        f"<div>On sale Jun 01, 2026 | 176 Pages | {code}</div>"
        f"<p>Collects {series} #{i}.</p>"
        f"<a href='/book/?isbn={noisy}'>{series} Vol. 4</a>"
        for i, code in enumerate(known, 1)
    }

    async def read(_client, url):
        if "www.googleapis.com" in url:
            return '{"totalItems":0}'
        if "comics.org/" in url:
            return "<p>No matching index</p>"
        if "/w/api.php" in url:
            return json.dumps(
                {
                    "parse": {
                        "title": series,
                        "text": "<p>Comic book. Publication date April 2025</p>",
                    }
                }
            )
        if "openlibrary.org" in url:
            return '{"docs":[]}'
        if "prhcomics.com/" in url and "isbn=" not in url:
            return ""
        if "isbn=" in url:
            code = url.split("isbn=")[-1]
            checked.append(code)
            return pages[code]
        raise AssertionError(url)

    monkeypatch.setattr(src, "read", read)
    monkeypatch.setattr(src, "MAX_PRODUCTS", len(known))
    result = await src.search(series, "DC Comics", 2025, known)
    assert {p.volume for p in result.products} == {1, 2, 3}
    assert noisy not in checked


# Bibliographic facts transcribed from distributor/publisher records. See
# docs/tpb/discovery.md for links, edition limitations and disagreements.
@pytest.mark.parametrize(
    ("series", "publisher", "heading", "isbn", "sale", "line", "expected"),
    [
        (
            "Superman",
            "DC Comics",
            "Superman Vol. 1: Supercorp",
            "9781779527967",
            "Nov 19, 2024",
            "Collects Superman (2023) #1-5",
            [("Superman (2023)", 1, 5)],
        ),
        (
            "Batman",
            "DC Comics",
            "Batman Vol. 1: Failsafe",
            "9781779524751",
            "Mar 12, 2024",
            "Collecting Batman #125-130!",
            [("Batman", 125, 130)],
        ),
        (
            "Detective Comics",
            "DC Comics",
            "Batman: Detective Comics Vol. 1: Gotham Nocturne: Overture",
            "9781779525253",
            "Jul 23, 2024",
            "Collects Detective Comics #1062-1065.",
            [("Detective Comics", 1062, 1065)],
        ),
        (
            "Green Lantern",
            "DC Comics",
            "Green Lantern Vol. 1: Back in Action",
            "9781779525093",
            "Jun 04, 2024",
            "Collects GREEN LANTERN #1-6 and KNIGHT TERRORS: GREEN LANTERN #1-2.",
            [("GREEN LANTERN", 1, 6), ("KNIGHT TERRORS: GREEN LANTERN", 1, 2)],
        ),
        (
            "Absolute Batman",
            "DC Comics",
            "Absolute Batman Vol. 1: The Zoo",
            "9781799505259",
            "Aug 05, 2025",
            "Collects Absolute Batman #1-6",
            [("Absolute Batman", 1, 6)],
        ),
        (
            "Absolute Superman",
            "DC Comics",
            "Absolute Superman Vol. 1: Last Dust of Krypton",
            "9781799505334",
            "Aug 19, 2025",
            "Collects Absolute Superman #1-6.",
            [("Absolute Superman", 1, 6)],
        ),
        (
            "Absolute Wonder Woman",
            "DC Comics",
            "Absolute Wonder Woman Vol. 1: The Last Amazon",
            "9781799505303",
            "Aug 12, 2025",
            "Collects Absolute Wonder Woman #1-7.",
            [("Absolute Wonder Woman", 1, 7)],
        ),
        (
            "Absolute Green Lantern",
            "DC Comics",
            "Absolute Green Lantern Vol. 1: Without Fear",
            "9781799505556",
            "Dec 09, 2025",
            "Collects Absolute Green Lantern #1-6.",
            [("Absolute Green Lantern", 1, 6)],
        ),
        (
            "X-Men",
            "Marvel",
            "X-Men By Jed Mackay Vol. 1: Homecoming",
            "9781302959364",
            "Mar 11, 2025",
            "COLLECTING: X-Men (2024) 1-6",
            [("X-Men (2024)", 1, 6)],
        ),
        (
            "Absolute Green Lantern",
            "DC Comics",
            "Absolute Green Lantern Vol. 4",
            "9781799515982",
            "Jun 01, 2027",
            "Collects Absolute Green Lantern #18-24.",
            [("Absolute Green Lantern", 18, 24)],
        ),
    ],
)
def test_discovery_publisher_records(series, publisher, heading, isbn, sale, line, expected):
    from pullbox.services.tpb import discovery_sources as src

    page = src.Page(
        f"<h1>{heading}</h1><div>Paperback</div><div>{publisher}</div>"
        f"<p>On sale {sale} | Pages | {isbn}</p><p>{line}</p>"
    )
    result = src.parse_product(
        page, series, publisher, isbn, "https://prhcomics.com/book/?isbn=" + isbn
    )
    assert result and result.isbn == isbn
    assert result.segments == tuple(
        src.Segment(title, tuple(range(lo, hi + 1))) for title, lo, hi in expected
    )


async def test_supercorp_44_owned_legacy_pending_and_rediscovery(library, monkeypatch):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    code = "9781779527967"
    desc = "Superman (2023) #1-5"
    product = src.Product(
        1,
        "Supercorp",
        code,
        "DC Comics",
        datetime(2024, 11, 19).date(),
        desc,
        src.parse_contents("Superman", desc),
        "https://prhcomics.com/book/?isbn=" + code,
    )
    result = src.SearchResult([product], False, [], True)
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start, series.comicvine_id = "Superman", 2023, 140123
        series.alternate_names = ["Superman Vol. 6"]
        db.add(Series(id=9, title="Superman", sort_title="Superman", year_start=2016))
        await db.flush()
        db.add(
            Issue(
                id=99,
                series_id=9,
                comicvine_id=5000,
                issue_number=1,
                issue_type=IssueType.ISSUE,
                status=IssueStatus.OWNED,
            )
        )
        for number in range(3, 45):
            issue = Issue(
                id=number + 10,
                series_id=1,
                issue_number=number,
                comicvine_id=5000 + number,
                issue_type=IssueType.ISSUE,
                status=IssueStatus.OWNED,
            )
            db.add(issue)
            await db.flush()
            path = settings.library_root / f"Superman-{number}.cbz"
            path.write_bytes((settings.library_root / "1.cbz").read_bytes())
            db.add(
                LibraryFile(
                    issue_id=issue.id,
                    file_name=path.name,
                    file_path=str(path),
                    file_size=path.stat().st_size,
                    file_modified_at=datetime.now(UTC),
                    file_format=FileFormat.CBZ,
                    library_root_id=1,
                )
            )
        await db.commit()
        # Cold library. No maps, prior ISBNs, writer credits or wiki run flag.
        report = await discovery.apply(
            db, 1, series, "DC Comics", result, set(), {}, settings.data_dir
        )
        await db.commit()
        assert report["added"] == 1
        initial = await shelf(1, None, db)
        assert sum(x["owned"] for x in initial["items"].values()) == 44
        original = initial["books"][0]
        assert original["confidence"] == "verified" and initial["details"][1]["eligible"]
        assert [r["issue_id"] for r in original["issues"]] == [1, 2, 13, 14, 15]
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        # The actual broken shape displayed in the mobile screenshot.
        labels = [
            "Superman (2023)",
            "Superman (2023–Present)",
            "Superman Vol. 6",
            "Superman",
            "Superman (2023)",
        ]
        broken = [
            dict(
                issue_id=None,
                series_id=None,
                comicvine_id=None,
                number=f"{i:02}",
                series_name=label,
            )
            for i, label in enumerate(labels, 1)
        ]
        plan.books = [{**original, "issues": broken}]
        await put(
            db,
            discovery.key(1),
            {
                **report,
                "phase": "attention",
                "notices": [
                    "TPB 1: Superman (2023) #1 awaiting exact catalogue match; add the series"
                ],
            },
        )
        await db.commit()
        visible = await shelf(1, None, db)
        assert visible["books"] == [original]
        assert visible["details"][1]["eligible"] and not visible["details"][1]["invalid"]
        assert not visible["discovery"]["notices"]
        assert plan.books[0]["issues"] == broken  # GET did not write.

        async def unexpected(*args):
            pytest.fail("Owned issues must not contact an acquisition provider")

        monkeypatch.setattr("pullbox.services.tpb.acquisition.resolve_pending", unexpected)
        prepared = await prepare_issues(
            1, SearchSelection(volume=1, revision=plan.revision), None, db, REQUEST
        )
        assert not prepared["targets"] and not prepared["notices"]
        assert plan.books == [original]
        plan.books = [{**original, "issues": broken}]
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        assert plan.books == [original]
        rev = plan.revision
        series = await db.get(Series, 1)
        repeat = await discovery.apply(
            db, 1, series, "DC Comics", result, {1}, report, settings.data_dir
        )
        await db.commit()
        assert plan.revision == rev and not repeat["added"]
        draft = Draft(revision=rev, books=[])
        draft.token = (await boundaries(1, draft, None, db, settings, REQUEST))["token"]
        await boundaries(1, draft, None, db, settings, REQUEST)
        prev = await state(db, discovery.key(1))
        auto = await discovery.apply(
            db, 1, series, "DC Comics", result, set(), prev, settings.data_dir
        )
        assert not auto["added"] and not plan.books
        manual = await discovery.enqueue(db, 1)
        await discovery.apply(db, 1, series, "DC Comics", result, set(), manual, settings.data_dir)
        assert plan.books == [original]


async def test_discovery_wrong_run_and_ambiguous_volume_stay_unbound(library):
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.maps import Ref, catalog, resolve

    factory, settings = library
    async with factory() as db:
        parent = await db.get(Series, 1)
        parent.title, parent.year_start = "Signal", 2023
        db.add(Series(id=8, title="Signal", sort_title="signal", year_start=2016))
        await db.flush()
        db.add(
            Issue(
                id=99,
                series_id=8,
                issue_number=1,
                comicvine_id=5900,
                issue_type=IssueType.ISSUE,
                status=IssueStatus.WANTED,
            )
        )
        await db.commit()
        for label in ("Signal Vol. 6", "Signal (2002)", "Signal Annual", "Signal (2016)"):
            ref = Ref(series_name=label, number="1")
            items = await catalog(db, 1, [ref], data_dir=settings.data_dir)
            mapped = resolve(Draft(books=[Book(volume=1, title="Test", issues=[ref])]), 1, items)
            assert mapped[0]["issues"][0]["issue_id"] == (99 if label == "Signal (2016)" else None)
        product = src.Product(
            1,
            "Reprint",
            "9781779527967",
            "DC Comics",
            datetime(2024, 1, 1).date(),
            "Signal (2016) #1",
            (src.Segment("Signal (2016)", (1,)),),
            "https://prhcomics.com/",
        )
        report = await discovery.apply(
            db,
            1,
            parent,
            "DC Comics",
            src.SearchResult([product], True, [], True),
            set(),
            {},
            settings.data_dir,
        )
        assert report["added"] == 0


async def test_discovery_pagination_and_restart_no_lost_isbn(library, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from pullbox.models.publisher import Publisher
    from pullbox.services.tpb import catalog_scan, discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    codes = ["9781779527967", "9781779525048", "9781779528537", "9781799501817"]
    async with factory() as db:
        db.add(Publisher(id=1, name="DC Comics"))
        await db.flush()
        parent = await db.get(Series, 1)
        parent.title, parent.year_start, parent.publisher_id = "Test Run", 2023, 1
        await discovery.enqueue(db, 1)
        await db.commit()
    calls = []

    async def read(client, url):
        calls.append(url)
        u = urlsplit(url)
        q = parse_qs(u.query)
        if u.hostname == "en.wikipedia.org":
            return "{}" if "api.php" in url else ""
        if u.hostname == "openlibrary.org":
            page = int(q["page"][0])
            if page == 1:
                return json.dumps({"numFound": 51, "docs": [{"title": "Unrelated"}] * 50})
            return json.dumps(
                {"numFound": 51, "docs": [{"title": "Test Run Vol. 1", "isbn": [codes[0]]}]}
            )
        if u.hostname == "www.googleapis.com":
            start = int(q["startIndex"][0])
            docs = (
                [{"volumeInfo": {"title": "Unrelated"}}] * 40
                if start == 0
                else [
                    {
                        "volumeInfo": {
                            "title": "Test Run Vol. 2",
                            "language": "en",
                            "industryIdentifiers": [{"type": "ISBN_13", "identifier": codes[1]}],
                        }
                    }
                ]
            )
            return json.dumps({"totalItems": 41, "items": docs})
        if u.hostname == "www.comics.org":
            return ""
        if u.path == "/" and not q:
            return ""
        if "s" in q:
            i = 3 if "page/2/" in u.path else 2
            next_page = "<a href='/page/2/'>Next</a>" if i == 2 else ""
            return f"<a href='/book/?isbn={codes[i]}'>Test Run Vol. {i + 1}</a>{next_page}"
        code = q["isbn"][0]
        n = codes.index(code) + 1
        return (
            f"<h1>Test Run Vol. {n}: Test {n}</h1><p>Paperback DC Comics</p>"
            f"<p>On sale May 04, 2027 | 144 Pages | {code}</p>"
            f"<p>Collects Test Run (2023) #{n}.</p>"
        )

    monkeypatch.setattr(src, "read", read)
    monkeypatch.setattr(catalog_scan, "REQUESTS_PER_SLICE", 4)
    monkeypatch.setattr(src, "MAX_PRODUCTS", 1)
    for i in range(15):
        # New sessions for each invocation emulate process restart.
        await discovery.one(factory, settings, 1, [])
        async with factory() as db:
            report = await state(db, discovery.key(1))
            cursor = await state(db, "discovery-cursor:1")
            if report["phase"] != "running":
                break
            assert report["incomplete"] and cursor["cursor"]["pending"]
            assert "ISBNs checked" in report["status"]
            assert "cursor" not in (await shelf(1, None, db))["discovery"]
    assert i >= 3 and not cursor and report["phase"] == "completed", report
    assert report["progress"]["checked"] == 4
    assert len(calls) == len(set(calls))
    async with factory() as db:
        data = await shelf(1, None, db)
        assert [b["isbn"] for b in data["books"]] == codes
        assert [b["issues"][0]["issue_id"] for b in data["books"]] == [1, 2, None, None]
        assert all(b["confidence"] == "verified" for b in data["books"])
        assert not data["details"][3]["eligible"]
        evidence = (await state(db, "discovery-evidence:1"))["facts"]
        assert "Open Library" in evidence["hints"][codes[0]]
        assert "Google Books" in evidence["hints"][codes[1]]
        await discovery.enqueue(db, 1)
        await db.commit()
    calls.clear()
    monkeypatch.setattr(catalog_scan, "REQUESTS_PER_SLICE", 35)
    await discovery.one(factory, settings, 1, [])
    async with factory() as db:
        report = await state(db, discovery.key(1))
        assert report["progress"]["cached"] == 4 and report["added"] == 0
        assert (await shelf(1, None, db))["revision"] == data["revision"]
    assert not any("/book/" in call for call in calls)


async def test_discovery_partial_without_primary_uses_open_edition(monkeypatch):
    import httpx

    from pullbox.services.tpb import discovery_sources as src

    code = "9781779527967"

    async def read(client, url):
        if "openlibrary.org/isbn" in url:
            return json.dumps(
                {
                    "title": "Signal Vol. 1: Flight",
                    "isbn_13": [code],
                    "languages": [{"key": "/languages/eng"}],
                    "publishers": ["DC Comics"],
                    "publish_date": "May 14, 2024",
                    "physical_format": "Paperback",
                    "description": {"value": "Collects Signal (2023) #1-6."},
                }
            )
        if "openlibrary.org/search" in url:
            return json.dumps({"docs": [{"title": "Signal Vol. 1", "isbn": [code]}]})
        httpx.Response(403, request=httpx.Request("GET", url)).raise_for_status()

    monkeypatch.setattr(src, "read", read)
    result = await src.search("Signal", "DC Comics", 2023, [])
    assert result.incomplete and not result.continuation
    (edition,) = result.products
    assert not edition.official and edition.isbn == code
    assert edition.segments[0].numbers == tuple(range(1, 7))


async def test_discovery_cooldown_and_repeated_page(monkeypatch):
    import httpx

    from pullbox.services.tpb import catalog_scan
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.discovery import select_target

    attempts = []

    async def read(client, url):
        if "googleapis" in url:
            attempts.append(url)
            if len(attempts) == 1:
                httpx.Response(429, request=httpx.Request("GET", url)).raise_for_status()
            return '{"totalItems":0}'
        if "openlibrary" in url:
            return json.dumps({"numFound": 155, "docs": [{"title": "Other"}] * 50})
        if "/w/api.php" in url:
            return "{}"
        return ""

    monkeypatch.setattr(src, "read", read)
    first = await src.search("Rain", "DC Comics", 2023, [])
    assert first.continuation and first.incomplete and len(attempts) == 1
    resume = first.continuation["resume_at"]
    assert (
        select_target(
            [(1, True)],
            {1: {"phase": "running", "manual": True, "resume_at": resume}},
            True,
            resume - 1,
        )
        is None
    )
    monkeypatch.setattr(catalog_scan.time, "time", lambda: resume + 2)
    second = await src.search("Rain", "DC Comics", 2023, [], continuation=first.continuation)
    assert len(attempts) == 2 and second.incomplete and not second.continuation
    assert any("Repeated page" in msg for msg in second.notices)


async def test_discovery_repair_orphan_and_protect_assembled(library):
    from pullbox.services.tpb import discovery, maintenance
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.maps import reconcile_map

    factory, settings, b = await online_setup(library)
    with maintenance.serving(settings):
        await worker.cycle(factory, settings, "build")
        (dest,) = settings.library_root.glob("TPB*.cbz")
        before = dest.read_bytes()
        async with factory() as db:
            data = await shelf(1, None, db)
            b = data["books"][0]
            # Missing row with stable CV, number and run may be rebound.
            broken = {**b, "issues": [{**b["issues"][0], "issue_id": 123456}, b["issues"][1]]}
            # Same volume's active transfer always protects the stored identity.
            assert await reconcile_map(db, 1, [broken], data["items"]) == [broken]
            other = {**broken, "volume": 7}
            mapped = await reconcile_map(db, 1, [other], data["items"])
            assert mapped[0]["issues"] == b["issues"]
            report = await discovery.apply(
                db,
                1,
                await db.get(Series, 1),
                "DC Comics",
                src.SearchResult([], False, ["Wikipedia unavailable"], False, incomplete=True),
                {1},
                {},
                settings.data_dir,
            )
            await db.commit()
            assert report["phase"] == "partial" and not report["notices"]
            assert (await shelf(1, None, db))["books"] == [b]
            assert dest.read_bytes() == before


async def test_discovery_cached_catalogue_multiseries_issue_without_provider(library, monkeypatch):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues
    from pullbox.providers.base import IssueSummary, SeriesMetadata, SeriesSearchResult

    class Offline:
        available = True

        async def search(self, query, year, limit):
            assert query == "independent" and year == 2023
            return [SeriesSearchResult("844", "Independent", 2023, None, 5, None, None, None)]

        async def series(self, cv):
            assert cv == 844
            return SeriesMetadata(
                "844", "Independent", None, 2023, None, None, None, None, None, 5, None
            )

        async def issues(self, cv):
            return [IssueSummary("887", 1.0, "Crossover", "2024-12-01", None, "issue", "1")]

    monkeypatch.setattr("pullbox.services.catalog.reader.get_catalog_reader", lambda: Offline())
    factory, settings = library
    async with factory() as db:
        b = Book(
            volume=1,
            title="Crossover",
            issues=[
                {"issue_id": 1},
                {"series_name": "Independent (2023)", "number": "1"},
                {"issue_id": 2},
            ],
        )
        await save(db, settings, b)
        prepared = await prepare_issues(1, SearchSelection(volume=1, revision=1), None, db, REQUEST)
        assert not prepared["notices"], prepared
        (target,) = prepared["targets"]
        assert target["series"] == "Independent" and target["year"] == 2023
        assert target["review"] and target["issue_id"] not in {1, 2}
        issue = await db.get(Issue, target["issue_id"])
        assert issue.comicvine_id == 887 and issue.series_id != 1
        assert not (await db.get(Series, issue.series_id)).monitored
        group = (await shelf(1, None, db))["books"][0]
        assert [ref["issue_id"] for ref in group["issues"]] == [1, target["issue_id"], 2]
        individual = await prepare_issues(
            1,
            SearchSelection(volume=1, revision=prepared["revision"], positions=[1]),
            None,
            db,
            REQUEST,
        )
        assert [t["issue_id"] for t in individual["targets"]] == [target["issue_id"]]


async def test_discovery_proposes_even_engine_owned_wrong_run(library):
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start = "Signal", 2023
        older = await db.get(Series, 2)
        older.title, older.year_start = "Signal", 2016
        old_issue = await db.get(Issue, 3)
        old_issue.issue_type = IssueType.ISSUE
        await db.commit()
        book_record = await save(
            db,
            settings,
            Book(
                volume=1,
                title="First",
                isbn="9781779527967",
                publisher="DC Comics",
                confidence="estimated",
                issues=[{"issue_id": 3}],
            ),
        )
        product = src.Product(
            1,
            "First",
            "9781779527967",
            "DC Comics",
            datetime(2024, 1, 1).date(),
            "Signal (2023) #1",
            (src.Segment("Signal (2023)", (1,)),),
            "https://prhcomics.com/",
        )
        result = src.SearchResult([product], False, [], True)
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        operator = await discovery.apply(
            db, 1, series, "DC Comics", result, {1}, {}, settings.data_dir
        )
        assert not operator["repaired"] and plan.books == [book_record]
        assert operator["proposals"]
        previous = {"managed": {"1": discovery.edition_fingerprint(book_record)}}
        repaired = await discovery.apply(
            db, 1, series, "DC Comics", result, {1}, previous, settings.data_dir
        )
        assert not repaired["repaired"] and plan.books == [book_record]
        assert repaired["proposals"][0]["book"]["issues"][0]["issue_id"] == 1
        assert repaired["proposals"][0]["book"]["confidence"] == "verified"
        await db.commit()
        assert (await db.get(Issue, 3)).series_id == 2 and (
            settings.library_root / "3.cbz"
        ).exists()


async def test_discovery_local_catalogue_enrolls_only_exact_missing_reference(library, monkeypatch):
    from pullbox.providers.base import IssueSummary, SeriesMetadata, SeriesSearchResult
    from pullbox.services.metadata_service import MetadataService
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    class Snapshot:
        available = True

        async def search(self, query, year, limit):
            return [SeriesSearchResult("540", "Elsewhere", 2025, "DC Comics", 9, None, None, None)]

        async def series(self, cv):
            return SeriesMetadata(
                "540", "Elsewhere", None, 2025, None, None, "DC Comics", None, None, 9, None
            )

        async def issues(self, cv):
            assert cv == 540
            return [
                IssueSummary(str(777 + n), float(n), "Other", None, None, "issue", str(n))
                for n in (1, 2)
            ]

    async def no_live(*args):
        pytest.fail("Automatic snapshot matching may not perform live searches")

    monkeypatch.setattr("pullbox.services.catalog.reader.get_catalog_reader", lambda: Snapshot())
    monkeypatch.setattr(MetadataService, "search_external_series", no_live)
    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start = "Signal", 2023
        line = "Signal (2023) #1, Elsewhere (2025) #2 and Signal (2023) #2"
        p = src.Product(
            1,
            "First",
            "9781779527967",
            "DC Comics",
            datetime(2026, 1, 1).date(),
            line,
            src.parse_contents("Signal", line),
            "https://prhcomics.com/",
        )
        await discovery.apply(
            db,
            1,
            series,
            "DC Comics",
            src.SearchResult([p], False, [], True),
            set(),
            {},
            settings.data_dir,
        )
        await db.commit()
        data = await shelf(1, None, db)
        refs = data["books"][0]["issues"]
        assert [r["comicvine_id"] for r in refs] == [101, 779, 102]
        assert not (await db.get(Series, refs[1]["series_id"])).monitored
        assert (await db.get(Issue, refs[1]["issue_id"])).status == IssueStatus.SKIPPED
        assert not await db.scalar(select(Issue.id).where(Issue.comicvine_id == 778))


def test_discovery_partial_edition_does_not_override_conflict():
    from dataclasses import replace

    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.catalog_scan import combine, read_index

    code = "9781779528537"
    p = src.Product(
        3,
        "The Dark Path",
        code,
        "DC Comics",
        datetime(2024, 12, 17).date(),
        "Superman #16-21",
        (src.Segment("Superman", tuple(range(16, 22))),),
        "https://prhcomics.com/book/?isbn=" + code,
    )
    page = src.Page(
        "<h1>The Dark Path</h1><p>Volume: 3</p><p>ISBN: 978-1-77952-853-7</p>"
        "<p>Collects Superman (DC, 2023 series) #16-18 and Knight Terrors: Superman (DC, 2023 series) #1-2.</p>"
    )
    correction = read_index(page, p, "Superman", 2023, "https://www.comics.org/issue/2688529/")
    assert correction and not correction.official
    (candidate,) = combine([p, correction], "Superman", 2023)
    assert candidate.printed_index and "distributor" in candidate.source
    assert not read_index(page, replace(p, isbn="9781779527967"), "Superman", 2023, p.source)
    assert not read_index(page, replace(p, volume=2), "Superman", 2023, p.source)
    for title in (
        "Series Vol. 2: The Story Deluxe Edition",
        "Series Vol. 2: Reprint",
        "Series Omnibus Vol. 2",
        "Series Vol. 2: Variant",
        "Other Series Vol. 2",
    ):
        assert src.trade_title("Series", title) is None
    assert not src.parse_contents("Test", "Test #1, material from Test #2")
    assert not src.parse_contents("Test", "Test #3-1")
    assert src.parse_contents("Test", "Test #2, #4, Hero and Friend #1, Test #3") == (
        src.Segment("Test", (2,)),
        src.Segment("Test", (4,)),
        src.Segment("Hero and Friend", (1,)),
        src.Segment("Test", (3,)),
    )


@pytest.mark.parametrize("reverse", [False, True])
async def test_discovery_overlapping_new_solicitations_hold_both_volumes(library, reverse):
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    products = [
        src.Product(
            volume,
            f"Trade {volume}",
            code,
            "DC Comics",
            datetime(2025, 1, 2).date(),
            contents,
            src.parse_contents("Signal", contents),
            "https://prhcomics.com/",
        )
        for volume, code, contents in [
            (1, "9781779527967", "Signal (2023) #1-2"),
            (2, "9781779525048", "Signal (2023) #2-3"),
        ]
    ]
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start = "Signal", 2023
        report = await discovery.apply(
            db,
            1,
            series,
            "DC Comics",
            src.SearchResult(products[::-1] if reverse else products, False, [], True),
            set(),
            {},
            settings.data_dir,
        )
        await db.commit()
        assert not report["added"] and report["phase"] == "completed"
        assert sorted(entry["book"]["volume"] for entry in report["proposals"]) == [1, 2]
        assert not (await shelf(1, None, db))["books"]


async def test_discovery_creator_change_uses_credits_of_collected_issues(library):
    from pullbox.models.creator import Creator, IssueCreator
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start = "Signal", 2016
        issue = await db.get(Issue, 2)
        issue.issue_number = 1062.0
        issue.store_date = datetime(2023, 1, 1).date()
        db.add(Creator(id=1, name="New Writer"))
        await db.flush()
        db.add(IssueCreator(issue_id=2, creator_id=1, role="Writer"))
        await db.commit()
        p = src.Product(
            1,
            "A new era",
            "9781779527967",
            "DC Comics",
            datetime(2024, 1, 1).date(),
            "Signal #1062-1065",
            (src.Segment("Signal", (1062, 1063, 1064, 1065)),),
            "https://prhcomics.com/",
            author="New Writer",
        )
        report = await discovery.apply(
            db,
            1,
            series,
            "DC Comics",
            src.SearchResult([p], False, [], True, ("Original Writer",), evidence={}),
            set(),
            {},
            settings.data_dir,
        )
        await db.commit()
        assert report["added"] == 1
        b = (await shelf(1, None, db))["books"][0]
        assert b["confidence"] == "verified"
        assert [r["issue_id"] for r in b["issues"]] == [2, None, None, None]


@pytest.mark.parametrize("gap", ["missing", "short", "repeat"])
async def test_discovery_catalogue_gap_is_not_complete(monkeypatch, gap):
    from urllib.parse import parse_qs, urlsplit

    import httpx

    from pullbox.services.tpb import discovery_sources as src

    pages = []

    async def read(client, url):
        if "openlibrary.org/search" in url:
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            pages.append(page)
            if page == 2 and gap == "missing":
                httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()
            rows = [{"key": str(i), "title": "Other"} for i in range(50)]
            if gap == "short":
                rows = rows[:2] if page == 1 else [{"key": "51", "title": "Other"}]
            return json.dumps({"numFound": 51, "start": (page - 1) * 50, "docs": rows})
        if "googleapis" in url:
            return '{"totalItems":0}'
        if "/w/api.php" in url:
            return "{}"
        return ""

    monkeypatch.setattr(src, "read", read)
    result = await src.search("Example", "DC Comics", 2023, [])
    assert pages == [1, 2]
    assert result.succeeded and result.incomplete
    assert result.progress["failed"] == 1
    assert any("openlibrary.org" in notice for notice in result.notices)


# Bibliographic fields only. Sources and limits of the replay are documented
# in docs/tpb/discovery.md. Test data must never seed the production scanner.
EVENTS = [
    (
        "9781779527561",
        "Superman: House of Brainiac",
        "Oct 22, 2024",
        "This volume collects Action Comics #1064-1066, Superman #13-15, and Superman: House of Brainiac Special #1, the full House of Brainiac story.",
        [
            ("Action Comics", (1064, 1065, 1066)),
            ("Superman", (13, 14, 15)),
            ("Superman: House of Brainiac Special", (1,)),
        ],
    ),
    (
        "9781799508694",
        "DC K.O. Superman",
        "Aug 11, 2026",
        "Collects Superman #28–35.",
        [("Superman", tuple(range(28, 36)))],
    ),
    (
        "9781799517948",
        "Superman: Kingdom of Zod",
        "Feb 09, 2027",
        "Collects Action Comics #1100-1102, Superman #41-42, Supergirl #16-17, Superman Unlimited #16-17, Superman Annual: Year One Thousand #1, Superman: Kingdom of Zod Special #1, and Summer of Supergirl Special #1—the full Kingdom of Zod story.",
        [
            ("Action Comics", (1100, 1101, 1102)),
            ("Superman", (41, 42)),
            ("Supergirl", (16, 17)),
            ("Superman Unlimited", (16, 17)),
            ("Superman Annual: Year One Thousand", (1,)),
            ("Superman: Kingdom of Zod Special", (1,)),
            ("Summer of Supergirl Special", (1,)),
        ],
    ),
]


def event_page(code, title, date, line):
    return (
        f"<h1>{title}</h1><div>Author Joshua Williamson</div>"
        f"<p>Paperback</p><p>DC Comics</p><p>On sale {date} | Pages | {code}</p>"
        f"<p>{line}</p>"
    )


@pytest.mark.parametrize("code,title,date,line,expected", EVENTS)
def test_standalone_event_contents_and_edition(code, title, date, line, expected):
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb import isbn
    from pullbox.services.tpb.maps import stable_id

    html = event_page(code, title, date, line)
    product = src.parse_product(src.Page(html), "Superman", "DC Comics", code, "prh")
    assert product and product.volume is None and product.title == title
    assert list(product.segments) == [src.Segment(name, numbers) for name, numbers in expected]
    assert "vol-none" not in src.dc_product_url("Superman", 2023, product)
    record = Book(
        book_id=stable_id(code),
        title=title,
        isbn=code,
        publisher="DC Comics",
        published=product.published,
    ).model_dump(mode="json")
    assert (
        covers.proof(
            "Superman",
            record,
            title,
            "DC Comics",
            str(product.published.year),
            "en",
            code,
            "Paperback",
        )
        == "Official cover verified"
    )
    assert (
        covers.proof(
            "Superman",
            record,
            title + " Vol. 6",
            "DC Comics",
            str(product.published.year),
            "en",
            code,
            "Paperback",
        )
        == "Wrong edition"
    )
    assert isbn.edition_match(
        "Superman",
        record,
        {
            "title": title,
            "publishers": ["DC Comics"],
            "languages": [{"key": "/languages/eng"}],
            "physical_format": "Paperback",
            "publish_date": date,
        },
    )
    assert not src.parse_product(
        src.Page(html.replace("Paperback", "Hardcover")), "Superman", "DC Comics", code, ""
    )
    assert not src.parse_product(
        src.Page(html.replace("Paperback", "Paperback Language: French")),
        "Superman",
        "DC Comics",
        code,
        "",
    )
    assert not src.parse_product(
        src.Page(html.replace(title, title + " Deluxe Edition")), "Superman", "DC Comics", code, ""
    )
    assert not src.parse_product(src.Page(html), "Absolute Superman", "DC Comics", code, "")


async def test_event_catalogue_discovery_order_identity_and_deletion(library, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from pullbox.models.creator import Creator, IssueCreator
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.maps import book_key, stable_id

    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start, series.comicvine_id = "Superman", 2023, 8765
        db.add(
            Series(
                id=3, title="Superman", sort_title="superman", year_start=2016, comicvine_id=8764
            )
        )
        db.add(Creator(id=1, name="Joshua Williamson"))
        await db.flush()
        for n in (13, 14, 15, 28, 41):
            db.add(
                Issue(
                    id=n,
                    series_id=1,
                    issue_type=IssueType.ISSUE,
                    issue_number=n,
                    comicvine_id=10000 + n,
                    status=IssueStatus.WANTED,
                    store_date=datetime(
                        {13: 2024, 14: 2024, 15: 2024, 28: 2025, 41: 2026}[n], 5, 1
                    ).date(),
                )
            )
            await db.flush()
            db.add(IssueCreator(issue_id=n, creator_id=1, role="Writer"))
        await db.commit()

        # Numbered books bracket the events. Preserve an operator's existing map.
        old = await save(
            db, settings, Book(volume=2, title="Before", issues=[{"series_id": 1, "number": "12"}])
        )
        entries = [
            *EVENTS,
            (
                "9781779528537",
                "Superman Vol. 3: Next",
                "Dec 17, 2024",
                "Collects Superman (2023) #16-18.",
                None,
            ),
            (
                "9781799510154",
                "Superman Vol. 7: Later",
                "Jan 19, 2027",
                "Collects Superman (2023) #36-40.",
                None,
            ),
            (
                "9781779527967",
                "A Flashback",
                "Mar 10, 2027",
                "Collects Superman (2016) #1-3.",
                None,
            ),
            (
                "9781779525048",
                "A Different World",
                "May 20, 2027",
                "Collects Superman (2023) #43 and Frontier #1.",
                None,
            ),
        ]
        pages = {
            code: event_page(code, title, date, line) for code, title, date, line, _ in entries
        }
        queries = []

        async def read(client, url):
            u = urlsplit(url)
            query = parse_qs(u.query)
            if u.hostname == "en.wikipedia.org":
                return "{}" if query else ""
            if u.hostname == "openlibrary.org":
                return '{"docs":[]}'
            if u.hostname == "www.googleapis.com":
                return '{"totalItems":0}'
            if u.hostname in {"www.comics.org", "www.dc.com"}:
                return ""
            if "s" in query:
                queries.append(query["s"][0])
                return "".join(
                    f"<a href='/book/?isbn={code}'>{title}</a>"
                    for code, title, *_ in reversed(entries)
                )
            if "isbn" in query:
                return pages[query["isbn"][0]]
            return ""

        monkeypatch.setattr(src, "read", read)
        scan = await src.search("Superman", "DC Comics", 2023, [])
        while scan.continuation:
            scan = await src.search(
                "Superman", "DC Comics", 2023, [], continuation=scan.continuation
            )
        assert queries == ["Superman"]
        assert not scan.incomplete
        report = await discovery.apply(db, 1, series, "DC Comics", scan, {2}, {}, settings.data_dir)
        await db.commit()
        data = await shelf(1, None, db)
        books = data["books"]
        assert [b["title"] for b in books] == [
            "Before",
            EVENTS[0][1],
            "Next",
            EVENTS[1][1],
            "Later",
            EVENTS[2][1],
            "A Different World",
        ], report
        assert [b["volume"] for b in books] == [2, None, 3, None, 7, None, None]
        assert books[0] == old and "book_id" not in old
        assert all(b["confidence"] == "verified" for b in books[1:])
        assert len({book_key(b) for b in books}) == 7
        assert [r["issue_id"] for r in books[1]["issues"]][3:6] == [13, 14, 15]
        assert len(books[5]["issues"]) == 12
        assert all(b["book_id"] == stable_id(b["isbn"]) for b in books[1:])
        assert all(b["book_id"] in data["details"] for b in books if not b["volume"])
        assert not data["details"][books[5]["book_id"]]["eligible"]
        scan.products.reverse()
        again = await discovery.apply(
            db, 1, series, "DC Comics", scan, set(), report, settings.data_dir
        )
        await db.commit()
        assert again["added"] == 0
        assert (await shelf(1, None, db))["revision"] == data["revision"]
        # JSON round trip and a deliberate event deletion do not affect its neighbors.
        plan = await db.scalar(select(TPBPlan).where(TPBPlan.series_id == 1))
        draft = Draft.model_validate_json(
            json.dumps({"books": books[:1] + books[2:], "revision": plan.revision})
        )
        preview = await boundaries(1, draft, None, db, settings, REQUEST)
        assert preview["books"] == books[:1] + books[2:]
        draft.token = preview["token"]
        await boundaries(1, draft, None, db, settings, REQUEST)
        seen = await state(db, discovery.key(1))
        auto = await discovery.apply(
            db, 1, series, "DC Comics", scan, set(), seen, settings.data_dir
        )
        assert auto["added"] == 0 and len(plan.books) == 6
        await discovery.apply(
            db, 1, series, "DC Comics", scan, set(), {**auto, "manual": True}, settings.data_dir
        )
        assert plan.books == books


@pytest.mark.parametrize(
    "contents",
    [
        "Collects #1-5.",
        "Collects Other #1–5.",
        "Collects Echo #1 and bonus material.",
        "Collects Echo #1-2, plus a special.",
    ],
)
def test_unrelated_event_and_incomplete_contents_do_not_claim_issues(contents):
    from pullbox.services.tpb import discovery_sources as src

    html = event_page(ISBN, "Echo: A Crisis", "Jun 13, 2026", contents)
    assert not src.parse_product(src.Page(html), "Echo", "DC Comics", ISBN, "")


async def test_standalone_publish_preserves_numbered_archive_and_restores(library):
    from xml.etree import ElementTree as ET

    from pullbox.services.tpb import automatic, discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    settings = settings.model_copy(update={"tpb_reader_root": None})
    async with factory() as db:
        original = await save(db, settings, book(101))
        await actions(1, Action(action="assemble", revision=1, volume=1), None, db, REQUEST)
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        original_state = await state(db, build_key(1, original))
        assert original_state["file"]
        series = await db.get(Series, 1)
        series.year_start = 2024
        html = event_page(
            EVENTS[0][0], "The Gathering", "Mar 06, 2025", "Collects Series 1 (2024) #2."
        )
        product = src.parse_product(src.Page(html), "Series 1", "DC Comics", EVENTS[0][0], "prh")
        assert product
        result = src.SearchResult([product], False, [], True)
        report = await discovery.apply(
            db, 1, series, "DC Comics", result, {1}, {}, settings.data_dir
        )
        await db.commit()
        view = await shelf(1, None, db)
        numbered, event = view["books"]
        key = event["book_id"]
        assert numbered == original and view["details"][1]["build"] == original_state
        assert not event["volume"] and view["details"][key]["eligible"]
        await actions(
            1, Action(action="assemble", revision=view["revision"], volume=key), None, db, REQUEST
        )
        await put(
            db,
            "settings",
            Preferences(enabled=True, automatic=True, in_place=True, mode="latest").model_dump(),
        )
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert await automatic.queue(db, settings)
        assert (await automatic.apply_pending(db, settings))["phase"] == "completed"
        data = await shelf(1, None, db)
        assert data["details"][key]["published"]
        assert data["items"][2]["owned"] and data["items"][2]["source_volume"] is None
        assert data["items"][2]["source_book_id"] == key
        path = settings.library_root / publication.archive_filename(event)
        assert "None" not in path.name and str(key) not in path.name
        with zipfile.ZipFile(path) as z:
            assert z.testzip() is None
            root = ET.fromstring(z.read("ComicInfo.xml"))
            assert root.find("Number") is None and root.findtext("Title") == "The Gathering"
        series = await db.get(Series, 1)
        repeat = await discovery.apply(
            db, 1, series, "DC Comics", result, set(), report, settings.data_dir
        )
        assert repeat["added"] == 0 and (await shelf(1, None, db))["books"] == [original, event]
        await put(
            db, "settings", Preferences(enabled=True, in_place=True, mode="issues").model_dump()
        )
        await db.commit()
        assert await automatic.queue(db, settings)
        assert (await automatic.apply_pending(db, settings))["phase"] == "completed"
        assert all((settings.library_root / f"{n}.cbz").exists() for n in (1, 2))


@pytest.mark.parametrize(
    "idx,stamp", [(0, "Tuesday, October 22nd, 2024"), (1, "Tuesday, August 11th, 2026")]
)
def test_dc_standalone_run_corroboration(idx, stamp):
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.catalog_scan import combine

    code, title, date, line, _ = EVENTS[idx]
    product = src.parse_product(
        src.Page(event_page(code, title, date, line)), "Superman", "DC Comics", code, "prh"
    )
    url = src.dc_product_url("Superman", 2023, product)
    assert url.endswith(("/superman-house-of-brainiac", "/dc-k-o-superman"))
    line = line if idx == 0 else "Collects the bestselling Superman #28-35."
    page = src.Page(
        f"<h1>{title.upper()}</h1><p>What is he collecting instead?</p><p>{line}</p>"
        f"<p>Series: SUPERMAN 2023</p><p>U.S. Price: 17.99</p><p>On Sale Date: {stamp}</p>"
    )
    corroborated = src.parse_dc_contents(page, "Superman", 2023, product, url)
    assert corroborated and corroborated.run_confirmed and product.segments == corroborated.segments
    assert not src.parse_dc_contents(page, "Superman", 2016, product, url)
    assert combine([product, corroborated], "Superman", 2023) == [corroborated]


def test_standalone_secondary_table_without_volume_column():
    from pullbox.services.tpb import discovery_sources as src

    html = f"""<p>DC Comics comic book. Publication date 2023</p>
        <h2>Collected editions</h2><table><tr><th>Title</th>
        <th>Contents</th><th>Format</th><th>Released</th><th>ISBN</th></tr>
        <tr><td>DC K.O.: Superman</td><td>Superman #28–35</td>
        <td>TPB</td><td>August 11, 2026</td><td>{EVENTS[1][0]}</td></tr></table>"""
    (p,) = src.wiki_products(
        {"parse": {"title": "Superman", "text": html}}, "Superman", "DC Comics", 2023
    )
    assert p.volume is None and p.title == "DC K.O.: Superman" and not p.official


async def test_event_alternate_isbn_duplicate_run_conflict_and_cross_plan(library):
    from dataclasses import replace

    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src
    from pullbox.services.tpb.maps import stable_id

    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        series.title, series.year_start = "Signal", 2023
        code = EVENTS[0][0]
        html = event_page(
            code, "The Fall", "Jun 13, 2026", "Collects Signal (2023) #1 and Series 2 #1."
        )
        p = src.parse_product(src.Page(html), "Signal", "DC Comics", code, "prh")
        assert p and not p.volume

        async def apply(products):
            return await discovery.apply(
                db,
                1,
                series,
                "DC Comics",
                src.SearchResult(products, False, [], True),
                set(),
                {},
                settings.data_dir,
            )

        ambiguous = replace(p, segments=(src.Segment("Signal", (1,)),))
        report = await apply([ambiguous])
        assert not report["added"] and not report["proposals"]
        assert any("no edition-specific run evidence" in n for n in report["diagnostics"])
        report = await apply([p, replace(p, volume=4)])
        assert not report["added"] and any("conflicting volume" in n for n in report["diagnostics"])
        overlapping = replace(
            p,
            isbn=EVENTS[1][0],
            title="A Different Event",
            segments=(src.Segment("Signal (2023)", (1, 2)),),
        )
        report = await apply([overlapping, p])
        assert not report["added"] and len(report["proposals"]) == 2
        duplicate = replace(p, isbn=EVENTS[2][0])
        report = await apply([p, duplicate])
        assert report["added"] == 1 and not report["proposals"]
        await db.commit()
        row = (await shelf(1, None, db))["books"][0]
        assert row["book_id"] == stable_id(row["isbn"])
        # Another title in the same crossover must not auto-publish a second copy.
        other = await db.get(Series, 2)
        other.year_start = 2023
        alt = replace(
            p,
            isbn=row["isbn"],
            segments=(src.Segment("Series 2 (2023)", (1,)), src.Segment("Signal (2023)", (1,))),
        )
        report = await discovery.apply(
            db,
            2,
            other,
            "DC Comics",
            src.SearchResult([alt], False, [], True),
            set(),
            {},
            settings.data_dir,
        )
        assert not report["added"] and any(
            "already mapped in series 1" in n for n in report["diagnostics"]
        )
        # A publisher subsequently numbering this same ISBN cannot create a second book.
        assert not (await apply([replace(p, volume=6, isbn=row["isbn"])]))["added"]
        assert (await shelf(1, None, db))["books"] == [row]


def test_crossover_ordinal_does_not_renumber_parent_series():
    from pullbox.services.tpb import discovery_sources as src

    title = "The Reckoning Vol. 2: The Return"
    html = event_page(ISBN, title, "Feb 10, 2026", "Collects Journey (2024) #17 and Dream #2.")
    product = src.parse_product(src.Page(html), "Journey", "DC Comics", ISBN, "prh")
    assert product and product.volume is None and product.title == title
    assert not src.parse_product(src.Page(html), "Another Journey", "DC Comics", ISBN, "prh")
    assert not src.parse_product(
        src.Page(html.replace("Journey (2024) ", "")), "Journey", "DC Comics", ISBN, "prh"
    )


def test_reading_order_uses_regular_primary_issues_only():
    from pullbox.services.tpb.maps import reading_order

    entry = {
        "volume": None,
        "book_id": 12345678,
        "issues": [
            {"issue_id": 99, "series_id": 2, "number": "1"},
            {"issue_id": None, "series_id": 1, "number": None},
            {"issue_id": 21, "series_id": 1, "number": "1"},
            {"issue_id": 31, "series_id": 1, "number": "17"},
            {"issue_id": None, "series_id": 1, "number": "15"},
        ],
    }
    assert reading_order(entry, 1, {21: {"kind": "annual"}, 31: {"kind": "issue"}})[0] == 15


async def test_isbn_lookup_is_read_only_and_inserts_unnumbered_candidate(library, monkeypatch):
    from pullbox.api.v1.tpb import ISBNLookup, lookup_boundary_isbn
    from pullbox.models.publisher import Publisher
    from pullbox.services.tpb import catalog_scan
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    async with factory() as db:
        db.add(Publisher(id=99, name="DC Comics"))
        await db.flush()
        parent = await db.get(Series, 1)
        parent.publisher_id, parent.year_start = 99, 2023
        await db.commit()
        await save(db, settings, Book(volume=1, title="Before", issues=[{"series_id":1,"number":"1"}]))
        await db.commit()

        async def lookup(series, publisher, year, code):
            assert code == "9781779527561" and publisher == "DC Comics" and year == 2023
            return [src.Product(None, "Event", code, publisher, datetime(2025,1,1).date(),
                "Series 1 (2023) #2 and Series 2 #1",
                (src.Segment("Series 1 (2023)",(2,)),src.Segment("Series 2",(1,))),
                "https://prhcomics.com/", run_confirmed=True)], []

        monkeypatch.setattr(catalog_scan, "lookup_isbn", lookup)
        result = await lookup_boundary_isbn(1, ISBNLookup(isbn="978-1779527561"), None, db, settings)
        candidate = result["options"][0]
        assert candidate["book"]["volume"] is None
        assert candidate["position"] == 2
        assert candidate["run_confirmed"]
        assert candidate["book"]["issues"][0]["issue_id"] == 2
        assert len((await shelf(1, None, db))["books"]) == 1


async def test_discovery_rejected_isbn_does_not_return_on_manual_scan(library):
    from pullbox.api.v1.tpb import RejectProposal, reject_discovery_proposal
    from pullbox.services.tpb import discovery
    from pullbox.services.tpb import discovery_sources as src

    factory, settings = library
    async with factory() as db:
        series = await db.get(Series, 1)
        product = src.Product(1, "Candidate", "9781779527561", "DC Comics",
            datetime(2026,1,1).date(), "Series 1 #1",
            (src.Segment("Series 1",(1,)),), "https://en.wikipedia.org/", official=False)
        result = src.SearchResult([product], True, [], True)
        report = await discovery.apply(db, 1, series, "DC Comics", result, set(), {}, settings.data_dir)
        await put(db, discovery.key(1), report)
        await db.commit()
        data = await shelf(1, None, db)
        proposal = data["discovery"]["proposals"][0]
        await reject_discovery_proposal(1, RejectProposal(revision=data["revision"], proposal_id=proposal["id"]),
            None, db, REQUEST)
        current = await state(db, discovery.key(1))
        assert not (await shelf(1, None, db))["discovery"]["proposals"]
        repeat = await discovery.apply(db, 1, series, "DC Comics", result, set(),
            {**current, "manual":True}, settings.data_dir)
        assert not repeat["added"] and not repeat["proposals"]


def test_discovery_custom_order_does_not_change_book_identity():
    from pullbox.services.tpb.discovery import merge_reading_order
    from pullbox.services.tpb.maps import build_key

    def entry(n, ordinal):
        return {"volume":ordinal, "title":str(n), "issues":[{"series_id":1,"number":str(n)}]}
    a,b,c = entry(1,1),entry(10,2),entry(5,3)
    assert merge_reading_order([a,b],[c],1,{}) == [a,c,b]
    reordered = merge_reading_order([b,a],[c],1,{})
    assert reordered == [b,a,c]
    assert build_key(1,reordered[0]) == build_key(1,b)


async def test_exact_isbn_provider_only_checks_one_edition(monkeypatch):
    from pullbox.services.tpb import catalog_scan
    from pullbox.services.tpb import discovery_sources as src

    code, title, stamp, contents, _ = EVENTS[0]
    calls = []

    async def read(client, url):
        calls.append(url)
        if "book/?isbn=" in url:
            return event_page(code, title, stamp, contents)
        if "dc.com/graphic-novels/" in url:
            return (
                f"<h1>{title}</h1><p>{contents}</p>"
                "<p>Series: SUPERMAN 2023</p><p>U.S. Price: 17.99</p>"
                "<p>On Sale Date: October 22, 2024</p>"
            )
        return ""

    monkeypatch.setattr(src, "read", read)
    products, diagnostics = await catalog_scan.lookup_isbn("Superman", "DC Comics", 2023, code)
    assert len(products) == 1 and products[0].volume is None
    assert products[0].isbn == code and products[0].segments
    assert len(calls) <= 6 and not any("search" in url for url in calls)


async def test_cross_series_embedded_annual_is_owned_and_matched_locally(library):
    from pullbox.api.v1.tpb import LocalReferenceLookup, lookup_local_boundary_issue
    from pullbox.services.tpb.maps import Ref, catalog, resolve

    factory, settings = library
    async with factory() as db:
        issue = await db.get(Issue, 3)
        issue.store_date = datetime(2026, 1, 1).date()
        ref = Ref(series_name="Series 2 2026 Annual", number="1")
        await db.commit()
        items = await catalog(db, 1, [ref], data_dir=settings.data_dir)
        row = resolve(Draft(books=[Book(volume=1,title="Event", issues=[ref])]), 1, items)[0]
        assert row["issues"][0]["issue_id"] == 3
        assert items[3]["owned"]
        result = await lookup_local_boundary_issue(1, LocalReferenceLookup(ref=ref), None, db, settings)
        assert result["match"]["issue_id"] == 3
        assert result["items"][3]["owned"]
        wrong = Ref(series_name="Series 2 2025 Annual", number="1")
        wrong_items = await catalog(db, 1, [wrong], data_dir=settings.data_dir)
        assert resolve(Draft(books=[Book(volume=1,title="Event",issues=[wrong])]),1,wrong_items)[0]["issues"][0]["issue_id"] is None


async def test_unqualified_cross_series_range_matches_only_with_complete_ended_run(library):
    from pullbox.api.v1.tpb import LocalReferenceLookup, lookup_local_boundary_issue
    from pullbox.services.tpb.maps import Ref, catalog, resolve

    factory, settings = library
    async with factory() as db:
        db.add_all([
            Series(id=8,title="Action Comics",sort_title="action comics",
                   year_start=1938,year_end=2011,issue_count=1),
            Series(id=9,title="Action Comics",sort_title="action comics",year_start=2016),
        ])
        await db.flush()
        db.add_all([
            Issue(id=80,series_id=8,issue_number=1,issue_type=IssueType.ISSUE,
                  comicvine_id=800,status=IssueStatus.WANTED),
            Issue(id=90,series_id=9,issue_number=1064,issue_type=IssueType.ISSUE,
                  comicvine_id=900,status=IssueStatus.OWNED),
            Issue(id=91,series_id=9,issue_number=1,issue_type=IssueType.ISSUE,
                  comicvine_id=901,status=IssueStatus.OWNED),
        ])
        await db.flush()
        for issue_id in (90,91):
            path = settings.library_root / f"{issue_id}.cbz"
            path.write_bytes((settings.library_root / "1.cbz").read_bytes())
            db.add(LibraryFile(issue_id=issue_id,file_name=path.name,file_path=str(path),
                file_size=path.stat().st_size,file_modified_at=datetime.now(UTC),
                file_format=FileFormat.CBZ,library_root_id=1))
        await db.commit()
        ref = Ref(series_name="Action Comics",number="1064")
        result = await lookup_local_boundary_issue(1,LocalReferenceLookup(ref=ref),None,db,settings)
        assert result["match"]["issue_id"] == 90 and result["items"][90]["owned"]
        # Both runs contain #1. Ownership alone cannot select the right run.
        ambiguous = Ref(series_name="Action Comics",number="1")
        result = await lookup_local_boundary_issue(1,LocalReferenceLookup(ref=ambiguous),None,db,settings)
        assert result["match"] is None
        assert set(result["items"]) == {80,91}
        assert result["items"][91]["owned"] and not result["items"][80]["owned"]
        # A partial old catalogue cannot rule its run out, even with a unique
        # local file in a newer run.
        (await db.get(Series,8)).issue_count=100
        await db.commit()
        result = await lookup_local_boundary_issue(1,LocalReferenceLookup(ref=ref),None,db,settings)
        assert result["match"] is None and result["items"][90]["owned"]
        explicit = Ref(series_name="Action Comics (2016 series)",number="1064")
        items = await catalog(db,1,[explicit],data_dir=settings.data_dir)
        row = resolve(Draft(books=[Book(volume=None,title="Event",issues=[explicit])]),1,items)[0]
        assert row["issues"][0]["issue_id"] == 90


async def test_multiseries_stale_skip_with_registered_file_is_owned(library):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues

    factory, settings = library
    async with factory() as db:
        (await db.get(Series, 2)).monitored = False
        (await db.get(Issue, 4)).status = IssueStatus.SKIPPED
        b = await save(db, settings, book(101, 104, 105))
        data = await shelf(1, None, db)
        assert data["items"][4]["owned"] and data["items"][5]["owned"]
        assert data["details"][1]["eligible"]
        assert (await db.get(Issue, 4)).status == IssueStatus.SKIPPED  # GET is read-only
        result = await prepare_issues(1, SearchSelection(revision=1, volume=1), None, db, REQUEST)
        assert result["targets"] == []
        assert result["notices"] == []
        assert (await db.get(Issue, 4)).status == IssueStatus.OWNED
        assert (await db.get(Issue, 5)).status == IssueStatus.OWNED
        paths, _ = await worker.snapshot(db, b, settings.data_dir)
        assert [p.name for p in paths] == ["1.cbz", "4.cbz", "5.cbz"]


async def test_stale_skip_does_not_claim_missing_disabled_or_manual_file(library):
    from pullbox.services.tpb.maps import Ref, catalog
    from pullbox.services.tpb.ownership import reconcile_individual_sources

    factory, settings = library
    async with factory() as db:
        (await db.get(Issue, 3)).status = IssueStatus.SKIPPED
        (await db.get(Issue, 3)).manual_skip = True
        (await db.get(Issue, 4)).status = IssueStatus.SKIPPED
        (settings.library_root / "4.cbz").unlink()
        refs = [Ref(issue_id=i, comicvine_id=100+i, series_id=2, number=str(i-2)) for i in (3,4,5)]
        items = await catalog(db, 1, refs, data_dir=settings.data_dir)
        assert not items[3]["owned"] and not items[4]["owned"]
        assert items[5]["owned"]
        (await db.get(LibraryRoot, 1)).enabled = False
        await db.flush()
        assert await reconcile_individual_sources(db, [r.model_dump() for r in refs]) == 0
        assert not (await catalog(db, 1, refs, data_dir=settings.data_dir))[5]["owned"]
        assert (await db.get(Issue, 5)).status == IssueStatus.SKIPPED


async def test_tpb_waiting_for_import_does_not_report_missing_or_repair_status(library):
    from pullbox.api.v1.tpb import SearchSelection, prepare_issues
    from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState

    factory, settings = library
    async with factory() as db:
        await save(db, settings, book(104))
        issue = await db.get(Issue, 4)
        issue.status = IssueStatus.DOWNLOADING
        f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == issue.id))
        await db.delete(f)
        db.add(DownloadHistory(
            issue_id=issue.id, title="Synthetic transfer", download_url="https://example.test/file",
            download_client=DownloadClientType.SABNZBD,
            state=DownloadState.COMPLETED, imported_at=None,
        ))
        await db.commit()
        data = await shelf(1, None, db)
        assert data["items"][4]["acquisition_status"] == "Waiting for import"
        result = await prepare_issues(1, SearchSelection(revision=1, volume=1), None, db, REQUEST)
        assert not result["targets"] and "Waiting for import" in result["notices"][0]
        assert issue.status == IssueStatus.DOWNLOADING


async def test_direct_intervention_is_not_an_active_download(library):
    from pullbox.models.direct_acquisition import DirectAcquisitionState
    from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
    from pullbox.services.direct_download_history_adapter import _sync_issue_status

    factory, _ = library
    async with factory() as db:
        issue = await db.get(Issue, 4)
        issue.status = IssueStatus.DOWNLOADING
        current = DownloadHistory(
            issue_id=issue.id, title="Synthetic transfer", download_url="pullbox-direct://attempt/99",
            download_client=DownloadClientType.DIRECT, state=DownloadState.FAILED,
        )
        db.add(current)
        await db.flush()
        attempt = SimpleNamespace(issue_id=issue.id, state=DirectAcquisitionState.INTERVENTION)
        await _sync_issue_status(db, attempt, history_id=current.id)
        assert issue.status == IssueStatus.OWNED  # original file was retained
        source = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == issue.id))
        await db.delete(source)
        issue.status = IssueStatus.DOWNLOADING
        await db.flush()
        await _sync_issue_status(db, attempt, history_id=current.id)
        assert issue.status == IssueStatus.WANTED
        issue.status = IssueStatus.DOWNLOADING
        db.add(DownloadHistory(
            issue_id=issue.id, title="Active transfer", download_url="https://example.test/other",
            download_client=DownloadClientType.SABNZBD, state=DownloadState.DOWNLOADING,
        ))
        await db.flush()
        await _sync_issue_status(db, attempt, history_id=current.id)
        assert issue.status == IssueStatus.DOWNLOADING


async def test_orphan_recovery_preserves_import_and_manual_skip(library, monkeypatch):
    from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
    from pullbox.tasks import download_recovery

    async def no_stalls(_session):
        return 0

    monkeypatch.setattr(download_recovery, "_recover_stalled_downloads", no_stalls)
    factory, _ = library
    async with factory() as db:
        for i in (3, 4):
            issue = await db.get(Issue, i)
            issue.status = IssueStatus.DOWNLOADING
            f = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
            await db.delete(f)
        (await db.get(Issue, 3)).manual_skip = True
        db.add(DownloadHistory(
            issue_id=4, title="Import", download_url="https://example.test/import",
            download_client=DownloadClientType.SABNZBD, state=DownloadState.POST_PROCESSING,
        ))
        await db.commit()
        await download_recovery._recover_orphaned_downloads(db)
        assert (await db.get(Issue, 3)).status == IssueStatus.SKIPPED
        assert (await db.get(Issue, 4)).status == IssueStatus.DOWNLOADING


async def test_direct_only_monitor_repairs_orphans_without_external_clients(library, monkeypatch):
    from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
    from pullbox.tasks import download_recovery, download_task

    factory, _ = library

    async def no_registry(_session):
        return None

    async def no_direct_retries():
        return 0

    async def no_stalls(_session):
        return 0

    monkeypatch.setattr(download_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(download_task, "_build_download_registry", no_registry)
    monkeypatch.setattr(download_task, "_process_direct_retry_pending", no_direct_retries)
    monkeypatch.setattr(download_task, "_last_recovery_check", -1000.0)
    monkeypatch.setattr(download_recovery, "_recover_stalled_downloads", no_stalls)
    async with factory() as db:
        for i in (3, 4, 5):
            (await db.get(Issue, i)).status = IssueStatus.DOWNLOADING
        for i in (4, 5):
            file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == i))
            await db.delete(file)
        db.add(DirectAcquisitionAttempt(
            issue_id=5, request_key="synthetic-active",
            provider_identity="fixture", provider_candidate_id="fixture-1",
            state=DirectAcquisitionState.DOWNLOADING,
        ))
        await db.commit()

    await download_task.monitor_downloads()

    async with factory() as db:
        assert (await db.get(Issue, 3)).status == IssueStatus.OWNED
        assert (await db.get(Issue, 4)).status == IssueStatus.WANTED
        # A genuine direct attempt may remain active without a history row.
        assert (await db.get(Issue, 5)).status == IssueStatus.DOWNLOADING
        from pullbox.services.tpb.maps import acquisition_labels
        assert (await acquisition_labels(db, {5}))[5] == "Direct transfer active"
