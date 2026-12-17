"""Synthetic TPB maps, covers, local jobs and reader lifecycle."""

import io
import json
import os
import zipfile
from datetime import UTC, datetime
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
from pullbox.services.tpb import archive, covers, publication, worker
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
            book(issue_range=(1, 3)),
            book(101, 101),
            book(999),
            book(101, confidence="verified"),
            Book(volume=1, title="Conflict", issues=[{"comicvine_id": 101, "issue_id": 2}]),
        ]:
            with pytest.raises(HTTPException):
                await save(db, settings, b, 1)
        await save(db, settings, book(104, 101, 103), 1)
        assert (await db.get(TPBPlan, 1)).revision == 2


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


async def test_import_rechecks_skips_and_missing(library):
    factory, settings = library
    async with factory() as db:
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
        (await db.get(Issue, 5)).status = IssueStatus.OWNED
        await db.commit()
    await worker.cycle(factory, settings, "build")
    async with factory() as db:
        assert "extras missing" in (await state(db, build_key(1, b)))["status"]
    assert len(list((settings.tpb_reader_root / "live").rglob("*.cbz"))) == 6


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
