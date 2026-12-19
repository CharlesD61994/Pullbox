"""Review an actual operator map in a narrow viewport and check the desktop shelf."""

import io
import os
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import expect


@pytest.mark.e2e
def test_tpb_shelf(authed_page, seeded_server):
    page = authed_page
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(seeded_server + "/settings?tab=media")
    panel = page.locator("#tpb")
    expect(panel).to_be_visible()
    page.on("dialog", lambda dialog: dialog.accept())
    panel.get_by_label("Enable TPB assembly").check()
    panel.get_by_text("Save TPB settings").click()
    expect(panel.get_by_text("TPB settings saved.")).to_be_visible()
    try:
        page.goto(seeded_server + "/series/1")
        shelf = page.locator(".tp.grouped")
        expect(shelf).to_be_visible()
        shelf.get_by_text("Boundaries", exact=True).first.click()
        editor = page.locator(".tp-editor-page")
        editor.get_by_text("+ Add TPB").click()
        editor.get_by_label("Volume (optional)").fill("1")
        editor.get_by_label("Collection title").fill("First Light")
        editor.get_by_label("From issue").fill("1")
        editor.get_by_label("Through issue").fill("2")
        editor.get_by_text("Replace order with range").click()
        editor.get_by_text("Done", exact=True).click()
        editor.get_by_text("Preview changes").click()
        editor.get_by_text("Confirm and save boundaries").click(timeout=7000)
        expect(editor.get_by_text("TPB boundaries saved.").first).to_be_visible()
        editor.locator(".tp-detail-back-button").click()
        expect(shelf.locator(".tp-title").get_by_text("First Light")).to_be_visible()
        shelf.get_by_label("Toggle TPB 1").click()
        expect(shelf.locator(".tp-issue")).to_have_count(3)
        expect(shelf.get_by_text("Uncollected issues · 1")).to_be_visible()
        shelf.get_by_label("Cover for TPB 1").click()
        editor = page.locator(".tp-detail-page")
        data = io.BytesIO()
        im = Image.new("RGB", (800, 1200), "#123352")
        draw = ImageDraw.Draw(im)
        draw.ellipse((105, 200, 695, 790), fill="#ffb53a")
        draw.polygon([(0, 1000), (450, 300), (800, 1000)], fill="#e14538")
        draw.text((65, 60), "FIRST LIGHT", font_size=104, fill="white")
        im.save(data, "PNG")
        editor.locator("input[type=file]").set_input_files(
            {"name": "sample.png", "mimeType": "image/png", "buffer": data.getvalue()}
        )
        editor.get_by_text("Keep and approve existing cover").click(timeout=7000)
        expect(
            editor.get_by_text("Existing cover manually approved", exact=False).first
        ).to_be_visible()
        editor.get_by_label("Back to series").click()
        expect(shelf.locator(".tp-cover img")).to_be_visible()
        for width, height in ((390, 844), (1380, 900)):
            page.set_viewport_size({"width": width, "height": height})
            assert shelf.evaluate("(e) => e.scrollWidth <= e.clientWidth + 1")
            if path := os.environ.get("TPB_SCREENSHOTS"):
                shelf.screenshot(path=Path(path) / f"shelf-{width}.png")
        page.set_viewport_size({"width": 390, "height": 844})
        shelf.get_by_text("Boundaries", exact=True).first.click()
        editor = page.locator(".tp-editor-page")
        editor.get_by_text("+ Add TPB").click()
        expect(editor.get_by_label("Volume (optional)")).to_have_value("")
        editor.get_by_label("Collection title").fill("Crossing Paths")
        editor.get_by_label("From issue").fill("3")
        editor.get_by_label("Through issue").fill("3")
        editor.get_by_text("Replace order with range").click()
        editor.get_by_text("Done", exact=True).click()
        editor.get_by_text("Preview changes").click()
        editor.get_by_text("Confirm and save boundaries").click(timeout=7000)
        expect(editor.get_by_text("TPB boundaries saved.").first).to_be_visible()
        editor.locator(".tp-detail-back-button").click()
        expect(shelf.get_by_label("Toggle TPB 1")).to_be_visible()
        expect(shelf.get_by_label("Toggle Crossing Paths")).to_be_visible()
        expect(shelf.get_by_label("Toggle TPB 2")).to_have_count(0)
        expect(shelf.locator(".tp-cover img")).to_be_visible()
        assert not errors, errors
    finally:
        page.evaluate("async () => { await tpbRequest('settings','PUT',{enabled:false}) }")


@pytest.mark.e2e
def test_individual_assemble_button_without_existing_build(authed_page, seeded_server):
    """Exercise the real Alpine binding and click on an unassembled, eligible TPB."""
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    requests = []
    shelf_data = {
        "enabled": True,
        "batch": True,
        "revision": 7,
        "default_mode": "latest",
        "in_place": True,
        "publication": {},
        "books": [
            {
                "volume": volume,
                "title": f"TPB {volume}",
                "confidence": "manual",
                "issues": [{"issue_id": volume}],
            }
            for volume in (1, 2)
        ],
        "items": {
            str(volume): {
                "issue_id": volume,
                "series_id": 1,
                "series": "Fixture",
                "number": str(volume),
                "owned": True,
                "status": "owned",
            }
            for volume in (1, 2)
        },
        "details": {
            str(volume): {
                "eligible": True,
                "blockers": [],
                "invalid": [],
                "cover": {},
                "build": {},
                "published": False,
                "transfers": [],
            }
            for volume in (1, 2)
        },
    }

    def queue_action(route):
        requests.append(route.request.post_data_json)
        shelf_data["details"][str(requests[-1]["volume"])]["build"] = {
            "queued": True,
            "status": "Queued",
        }
        route.fulfill(json={"queued": 1})

    page.route("**/api/v1/tpb/1", lambda route: route.fulfill(json=shelf_data))
    page.route("**/api/v1/tpb/1/actions", queue_action)
    page.goto(seeded_server + "/series/1")
    page.get_by_label("Actions for TPB 2").click()
    dialog = page.locator(".tp-detail-page")
    assemble = dialog.locator("button.tp-detail-primary")
    expect(assemble).to_have_text("Assemble")
    expect(assemble).to_be_enabled()
    assemble.click()
    expect(dialog.get_by_text("TPB 2 queued for assembly.")).to_be_visible()
    expect(assemble).to_be_disabled()
    expect(dialog.get_by_text("Queued · preparing files", exact=True)).to_be_visible()
    shelf_data["details"]["2"]["progress"] = 0
    expect(dialog.get_by_text("Assembling 0/1 issues", exact=True)).to_be_visible()
    shelf_data["details"]["2"]["progress"] = 1
    expect(dialog.get_by_text("Verifying archive…", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Back to series").click()
    direct = page.get_by_role("button", name="Assemble TPB 1")
    expect(direct).to_be_enabled()
    direct.click()
    expect(
        page.locator(".tp-shelf-feedback").get_by_text("TPB 1 queued for assembly.")
    ).to_have_text("TPB 1 queued for assembly.")
    assert requests == [
        {"action": "assemble", "revision": 7, "volume": 2, "url": "", "file": ""},
        {"action": "assemble", "revision": 7, "volume": 1, "url": "", "file": ""},
    ]


@pytest.mark.e2e
@pytest.mark.parametrize("standalone", [False, True])
def test_cross_series_magnifiers(authed_page, seeded_server, standalone):
    """Exercise Alpine's nested row index, the group button and the real fetch paths."""
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    errors, calls = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    data = {
        "enabled": True,
        "batch": True,
        "revision": 3,
        "default_mode": "latest",
        "in_place": True,
        "publication": {},
        "books": [
            {
                "volume": 1,
                "title": "Crossover",
                "confidence": "verified",
                "issues": [{"issue_id": 1}, {"issue_id": 92}],
            }
        ],
        "items": {
            "1": {
                "issue_id": 1,
                "series_id": 1,
                "series": "Main",
                "number": "1",
                "kind": "issue",
                "owned": True,
                "status": "owned",
            },
            "92": {
                "issue_id": 92,
                "series_id": 7,
                "series": "Elsewhere",
                "number": "1",
                "kind": "annual",
                "owned": False,
                "status": "wanted",
            },
        },
        "details": {
            "1": {
                "eligible": False,
                "blockers": [],
                "invalid": [],
                "cover": {},
                "build": {},
                "published": False,
                "transfers": [],
            }
        },
    }

    key = 170285467123456 if standalone else 1
    label = "Crossover" if standalone else "TPB 1"
    if standalone:
        data["books"][0].update(volume=None, book_id=key)
        data["details"][str(key)] = data["details"].pop("1")

    def prepare(route):
        calls.append(route.request.post_data_json)
        route.fulfill(json={"notices": [], "targets": [data["items"]["92"]], "revision": 3})

    def download(route):
        calls.append(route.request.url.split("/api/v1/")[1])
        route.fulfill(json={"status": "no_results"})

    page.route("**/api/v1/tpb/1", lambda route: route.fulfill(json=data))
    page.route("**/api/v1/tpb/1/prepare-issues", prepare)
    page.route("**/api/v1/issues/*/download", download)
    page.goto(seeded_server + "/series/1")
    card = page.locator(".tp-volume-card")
    expect(card.get_by_text("Multi-series")).to_be_visible()
    if standalone:
        expect(card.get_by_text("Crossover", exact=True)).to_be_visible()
        expect(card).not_to_contain_text(str(key))
        expect(card).not_to_contain_text("TPB null")
    card.get_by_label("Toggle " + label).click()
    buttons = card.get_by_label("Search missing issue")
    expect(buttons.first).to_be_disabled()
    with page.expect_response("**/api/v1/issues/92/download", timeout=7000):
        buttons.last.click()
    with page.expect_response("**/api/v1/issues/92/download", timeout=7000):
        card.get_by_label("Download missing issues for " + label).click()
    assert calls == [
        {"volume": key, "positions": [1], "revision": 3},
        "issues/92/download",
        {"volume": key, "positions": None, "revision": 3},
        "issues/92/download",
    ]
    assert not errors, errors
