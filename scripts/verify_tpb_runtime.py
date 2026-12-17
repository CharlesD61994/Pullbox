"""Exercise the packaged application offline, on the smoke container's disposable volume."""

from __future__ import annotations

import io
import os
import sqlite3
import ssl
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from PIL import Image

from pullbox.app import STATIC_DIR
from pullbox.services.tpb.archive import assemble, store
from pullbox.services.tpb.maps import Book, Preferences, Ref


def check(ok: bool, message: str) -> None:
    if not ok:
        raise SystemExit(message)


def check_runtime() -> None:
    check(os.geteuid() == os.getegid() == 65532, "Unexpected runtime user or group")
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


def check_migrations() -> None:
    with sqlite3.connect("file:/data/pullbox.db?mode=ro", uri=True) as db:
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity")
        db.execute("SELECT id, revision, books, series_id FROM tpb_plans LIMIT 0")
        db.execute("SELECT id, revision, key, value FROM tpb_state LIMIT 0")
        print(
            "Alembic revision", db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        )


def png(color: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (100, 150), color).save(buf, format="PNG")
    return buf.getvalue()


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
    check_runtime()
    check_migrations()
    check_assembly(sys.argv[1] == "restart")
    print("Native tools, assets, SQLite and TPB assembly verified", sys.argv[1])
