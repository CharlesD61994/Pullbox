"""Exercise the packaged application offline, on the smoke container's disposable volume."""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
import ssl
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from alembic.config import Config
from alembic.script import ScriptDirectory
from PIL import Image
from PIL import __version__ as pillow_version

from alembic import command
from pullbox.app import STATIC_DIR
from pullbox.core.rar_backend import configure_rarfile_backend
from pullbox.services.tpb.archive import assemble, store
from pullbox.services.tpb.maps import (
    Book,
    Draft,
    Preferences,
    Ref,
    assembly_blockers,
    eligible,
    hydrate_pending,
    resolve,
)

PULLBOX_130 = "n5h6i7j8k901"
DATABASE = Path("/data/pullbox.db")


def check(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def migration_config() -> Config:
    return Config("/app/alembic/alembic.ini")


def check_migration_files(manifest: str, public: bool) -> None:
    """Check the checkout against the image before Alembic can obscure access errors."""
    root = Path("/app/alembic")
    for directory in (root.parent, root, root / "versions"):
        check(os.access(directory, os.R_OK | os.X_OK), f"Cannot traverse {directory}")
        if public:
            check(not os.access(directory, os.W_OK), f"Writable directory: {directory}")
    expected = set()
    for line in manifest.splitlines():
        digest, name = line.split("  ", 1)
        path = Path("/app") / name
        check(path.is_file() and not path.is_symlink(), f"Missing migration asset: {path}")
        check(hashlib.sha256(path.read_bytes()).hexdigest() == digest, f"Changed asset: {path}")
        if public:
            check(not os.access(path, os.W_OK), f"Writable migration asset: {path}")
        if path.parent == root / "versions" and path.suffix == ".py":
            expected.add(path)
    check(bool(expected) and expected == set((root / "versions").glob("*.py")), "Revision mismatch")
    scripts = ScriptDirectory.from_config(migration_config())
    loaded = {Path(revision.path) for revision in scripts.walk_revisions()}
    check(loaded == expected, f"Unexpected Alembic revision set: {loaded ^ expected}")
    print(f"UID/GID 65532:65532 read and loaded all {len(loaded)} migrations")


def prepare_upgrade() -> None:
    """Create a populated 1.3.0 database by applying its actual migration chain."""
    check(not DATABASE.exists(), "Upgrade fixture needs an empty test volume")
    command.upgrade(migration_config(), PULLBOX_130)
    with sqlite3.connect(f"file:{DATABASE}?mode=rw", uri=True) as db:
        check(
            db.execute("SELECT version_num FROM alembic_version").fetchall() == [(PULLBOX_130,)],
            "Unexpected starting revision",
        )
        db.execute(
            "INSERT INTO series (id, title, sort_title, status, issue_count, monitored, "
            "series_type, alternate_names, created_at, updated_at) VALUES "
            "(42, 'Fixture', 'fixture', 'CONTINUING', 1, 1, 'STANDARD', '[]', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        db.execute(
            "INSERT INTO issues (series_id, issue_number, issue_number_text, status, issue_type, "
            "manual_skip, created_at, updated_at) VALUES "
            "(42, 1, '1', 'SKIPPED', 'ANNUAL', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
    print(f"Prepared Pullbox 1.3.0 at {PULLBOX_130}")


def check_dependencies(public: bool) -> None:
    check(int(pillow_version.split(".")[0]) >= 13, "Pillow security update missing")
    if public:
        # SQLite reports 3.54.1 for both the vulnerable r0 and patched r1.
        subprocess.run(
            [
                "apk",
                "--no-network",
                "info",
                "-e",
                "busybox>=1.38.0-r13",
                "sqlite-libs>=3.54.1-r1",
                "libcurl>=8.24.0",
                "7zip>=26.06",
                "libexpat>=2.11.0",
                "crypto++",
                "poppler-utils",
                "icu-data-full",
            ],
            check=True,
            timeout=10,
        )
        # The Alpine backport has this literal in ash's new recursion guard.
        # Check only the reviewed revision. Later builds get no Grype exception.
        backport = subprocess.run(
            ["apk", "--no-network", "info", "-e", "busybox=1.38.0-r13"],
            check=False,
            timeout=10,
        )
        check(backport.returncode in {0, 1}, "Cannot identify the installed BusyBox revision")
        if backport.returncode == 0:
            check(
                b"function recursion limit exceeded" in Path("/bin/busybox").read_bytes(),
                "Missing BusyBox CVE-2026-38755 backport",
            )
            print("Verified Alpine BusyBox 1.38.0-r13 ash recursion guard")
        check(sqlite3.sqlite_version_info >= (3, 54, 1), "Unexpected SQLite runtime")
    print("Pillow", pillow_version, "SQLite", sqlite3.sqlite_version)

    # Exercise real file formats and codecs under the runtime UID without network access.
    configure_rarfile_backend()
    with TemporaryDirectory() as scratch:
        directory = Path(scratch)
        page = png("blue")
        (directory / "page.png").write_bytes(page)
        subprocess.run(
            ["7z", "a", "-t7z", "book.cb7", "page.png"],
            cwd=directory,
            capture_output=True,
            check=True,
            timeout=10,
        )
        result = subprocess.run(
            ["7z", "x", "-so", "book.cb7", "page.png"],
            cwd=directory,
            capture_output=True,
            check=True,
            timeout=10,
        )
        check(result.stdout == page, "7-Zip changed the test page")
        with Image.open(io.BytesIO(page)) as source:
            source.save(directory / "page.pdf", "PDF")
        subprocess.run(
            ["pdftoppm", "-singlefile", "-png", "-r", "72", "page.pdf", "render"],
            cwd=directory,
            capture_output=True,
            check=True,
            timeout=10,
        )
        with Image.open(directory / "render.png") as rendered:
            rendered.load()
            check(rendered.size == (100, 150), "Incorrect PDF render dimensions")
    print("UnRAR, CB7 and PDF rendering verified")


def check_runtime() -> None:
    check(ssl.create_default_context().cert_store_stats()["x509_ca"] > 0, "Missing CA roots")
    ZoneInfo("America/Toronto")
    for directory in ("/data", "/downloads", "/imports", "/comics/.covers"):
        check(os.access(directory, os.W_OK), f"Cannot write to {directory}")
    for asset in (
        "css/tailwind.css",
        "js/htmx.min.js",
        "js/tpb.js",
        "../templates/partials/tpb_shelf.html",
    ):
        check((STATIC_DIR / asset).stat().st_size > 0, f"Missing asset {asset}")

    for cmd in (["7z", "i"], ["pdfinfo", "-v"], ["pdftoppm", "-v"]):
        subprocess.run(cmd, timeout=10, capture_output=True, check=True)
    rar = subprocess.run(["unrar"], timeout=10, capture_output=True, check=False)
    check(b"UNRAR" in rar.stdout, "Cannot start UnRAR")
    bridge = subprocess.run(
        ["pullbox-mega-bridge"], input=b"", timeout=10, capture_output=True, check=False
    )
    check(
        bridge.returncode == 2 and b"mega_bridge_protocol_error" in bridge.stdout,
        "MEGA bridge failed its offline protocol check",
    )
    for license_file in ("unrar/license.txt", "mega-sdk/LICENSE"):
        check((Path("/usr/share/licenses") / license_file).stat().st_size > 0, license_file)


def check_migrations(upgraded: bool) -> None:
    head = ScriptDirectory.from_config(migration_config()).get_current_head()
    with sqlite3.connect(f"file:{DATABASE}?mode=ro", uri=True) as db:
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity")
        check(not db.execute("PRAGMA foreign_key_check").fetchall(), "SQLite foreign keys")
        check(
            db.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)],
            "Database did not reach the packaged Alembic head",
        )
        db.execute("SELECT id, revision, books, series_id FROM tpb_plans LIMIT 0")
        db.execute("SELECT id, revision, key, value FROM tpb_state LIMIT 0")
        if upgraded:
            tracked = db.execute(
                "SELECT s.title, s.monitored, i.issue_number_text, i.status, i.issue_type, "
                "i.manual_skip FROM series s JOIN issues i ON s.id = i.series_id WHERE s.id=42"
            ).fetchall()
            check(
                tracked == [("Fixture", 1, "1", "SKIPPED", "ANNUAL", 1)],
                "Upgrade changed existing series or issue tracking",
            )
        print("Alembic revision", head)


def png(color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (100, 150), color).save(buf, format="PNG")
    return buf.getvalue()


def check_boundaries() -> None:
    """Exercise series imports and future-reference binding in the packaged code."""
    first = dict(
        issue_id=1, comicvine_id=101, series_id=42, number="1", kind="issue",
        status="owned", owned=True, ambiguous=False, has_file=True, root_enabled=True,
    )
    items = {1: first}
    draft = Draft(
        books=[
            Book(volume=1, title="First", issue_range=(1, 1)),
            Book(volume=2, title="Future", issue_range=(2, 3)),
            Book(volume=3, title="Special", issues=[Ref(comicvine_id=999)]),
        ]
    )
    books = resolve(draft, 42, items)
    check(len(books) == 3 and eligible(books[0], items), "Series map import failed")
    check(not eligible(books[1], items), "Future issue must not be owned")
    check(not eligible(books[2], items), "Unknown Comic Vine issue must not be owned")
    check(
        "not yet catalogued" in assembly_blockers(books[1], items)[0],
        "Missing assembly diagnostic",
    )
    items[2] = {
        **first, "issue_id": 2, "comicvine_id": 102, "number": "2",
        "status": "wanted", "owned": False, "has_file": False,
    }
    updated = hydrate_pending(books, 42, items)
    check(updated[0] == books[0], "Unchanged TPB mapping was modified")
    check(updated[1]["issues"][0]["issue_id"] == 2, "Future issue did not bind")
    check(updated[1]["issues"][1]["issue_id"] is None, "Uncatalogued issue was invented")
    check(not eligible(updated[1], items), "Unowned issue must block assembly")
    print("Series-wide boundaries, pending references and assembly diagnostics verified")


def check_assembly(restarted: bool) -> None:
    root = Path("/data/assembly-smoke")
    issue = root / "synthetic.cbz"
    page, cover = png("blue"), png("red")
    if not restarted:
        root.mkdir()
        with ZipFile(issue, "x") as source:
            source.writestr("01.png", page)
    book = Book(volume=1, title="Synthetic", issues=[Ref(issue_id=1)])
    prefs = Preferences()
    check(not prefs.enabled and prefs.mode == "legacy", "Unsafe TPB defaults")
    name = assemble(
        root,
        "Fixture",
        book.model_dump(),
        [issue],
        ["Fixture #1"],
        store(root, cover, ".png"),
        prefs,
    )
    with ZipFile(root / name) as cbz:
        check(cbz.testzip() is None, "Invalid CBZ")
        check(cbz.namelist() == ["000001.png", "000002.png", "ComicInfo.xml"], "Unexpected pages")
        check(cbz.read("000001.png") == cover and cbz.read("000002.png") == page, "Page order")
        check(b"Locally assembled TPB" in cbz.read("ComicInfo.xml"), "Invalid metadata")
    check(len(list(root.glob("*.cbz"))) == 2, "Rebuild duplicated the collection")


if __name__ == "__main__":
    check(os.geteuid() == os.getegid() == 65532, "Unexpected runtime user or group")
    if sys.argv[1] == "prepare":
        check_migration_files(sys.argv[2], public=sys.argv[3] == "public")
        check_dependencies(sys.argv[3] == "public")
        prepare_upgrade()
        sys.exit(0)
    check_runtime()
    check_migrations(sys.argv[1] == "upgrade")
    check_boundaries()
    check_assembly(sys.argv[1] == "restart")
    print("Native tools, assets, SQLite and TPB assembly verified", sys.argv[1])
