"""Browser checks of the built paper-only frontend; no backend or broker.
Run after npm ci && npm run build in frontend, with Playwright 1.57.0
and its Chromium installed. All API responses are intercepted test fixtures.
This is not screen-reader, financial correctness, or release acceptance.
"""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DIST = Path(__file__).resolve().parents[1] / "dist"
POLICY_PATH = "/v1/risk/policy"
CAPS_PATH = "/v1/system/capabilities"
POLICY = {
    "mode": "paper", "starting_virtual_equity": "100000",
    "max_planned_trade_risk_fraction": "0.005",
    "max_instrument_allocation_fraction": "0.10",
    "daily_loss_shutdown_fraction": "0.02", "rebalance_frequency": "daily",
}
CAPS = {
    "market": ["US_STOCKS", "US_ETFS"], "research_enabled": True,
    "paper_orders_enabled": False, "live_orders_enabled": False,
    "rebalance_frequency": "daily",
}


def exercise(browser, origin, width, reference):
    context = browser.new_context(
        viewport={"width": width, "height": 900}, service_workers="block"
    )
    api_reads, prohibited = [], []

    def intercept(route):
        req = route.request
        parts = urlsplit(req.url)
        if (f"{parts.scheme}://{parts.netloc}" != origin
                or req.method != "GET"):
            prohibited.append((req.method, req.url))
            route.abort()
        elif parts.path in (POLICY_PATH, CAPS_PATH):
            api_reads.append(parts.path)
            # One bad reference is sufficient to reject the pair; the other
            # endpoint still returns the approved fixture for the mixed cases.
            if reference == "unavailable":
                route.fulfill(status=503, content_type="application/json",
                              body='{"detail":"fixture unavailable"}')
            elif reference == "looser-policy" and parts.path == POLICY_PATH:
                route.fulfill(status=200, json={
                    **POLICY, "max_planned_trade_risk_fraction": "0.0050000000000000001",
                })
            elif reference == "unexpected-revision" and parts.path == POLICY_PATH:
                route.fulfill(status=200, json={**POLICY, "effective_policy_revision": "old-fixture"})
            elif reference == "live-enabled" and parts.path == CAPS_PATH:
                route.fulfill(status=200, json={**CAPS, "live_orders_enabled": True})
            elif reference == "partial-json" and parts.path == CAPS_PATH:
                route.fulfill(status=206, json=CAPS)
            elif reference == "wrong-media-type" and parts.path == POLICY_PATH:
                route.fulfill(status=200, content_type="text/html", body="<html>fixture</html>")
            elif reference == "malformed-json" and parts.path == CAPS_PATH:
                route.fulfill(status=200, content_type="application/json", body="{")
            else:
                route.fulfill(status=200, json=(
                    POLICY if parts.path == POLICY_PATH else CAPS
                ))
        elif parts.path == "/" or parts.path.startswith("/assets/") or parts.path == "/favicon.ico":
            route.continue_()
        else:
            prohibited.append((req.method, req.url))
            route.abort()

    context.route("**/*", intercept)
    try:
        page = context.new_page()
        page.goto(origin + "/")
        status = page.locator(".top-right [role=status]")
        expect(status).to_have_text(
            "Offline preview — reference GET endpoints unavailable or unverified"
            if reference != "verified" else "Reference GET checks passed — portfolio unverified"
        )
        expect(page.get_by_role("heading", name="Unattended paper execution BLOCKED — P0 #42")).to_be_visible()
        expect(page.locator(".top-center").get_by_text("PAPER ONLY", exact=True)).to_be_visible()
        expect(page.locator(".top-center").get_by_text("SYNTHETIC DATA", exact=True)).to_be_visible()
        figures = page.get_by_role("group", name="Paper account figures unavailable — no verified snapshot")
        expect(figures.get_by_text("Unavailable", exact=True)).to_have_count(8)
        expect(page.get_by_text("UNKNOWN — not attested", exact=True)).to_be_visible()
        expect(page.get_by_text("UNAVAILABLE — NOT ZERO POSITIONS.", exact=True)).to_be_visible()
        expect(page.get_by_text("NOT VERIFIED — NOT AN EMPTY JOURNAL.", exact=True)).to_be_visible()
        # Even rejected reference values cannot become the displayed policy.
        expect(page.locator(".metrics .metric strong")).to_have_text(
            ["$100,000", "0.5%", "10.0%", "2.0%"]
        )
        safety = page.locator(".monitor-safety")
        expect(safety.locator("dd")).to_have_text([
            "UNKNOWN — not attested", "NOT VERIFIED", "NOT AVAILABLE",
            "NOT AVAILABLE", "NOT VERIFIED", "NOT AVAILABLE",
        ])

        # Native keyboard traversal, not programmatic focusing of the regions.
        page.keyboard.press("Tab")
        expect(page.get_by_role("link", name="Skip to main content")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("#main-content")).to_be_focused()
        for name in ("Positions and pending exposure table, horizontally scrollable",
                     "Decision journal table, horizontally scrollable"):
            region = page.get_by_role("region", name=name)
            page.keyboard.press("Tab")
            expect(region).to_be_focused()
            if width == 320:
                assert region.evaluate("(e) => e.scrollWidth > e.clientWidth")
                page.keyboard.press("End")
                page.keyboard.press("ArrowRight")
                expect(region).to_be_focused()
                # Keyboard scrolling is animated in Chromium; poll the actual position.
                page.wait_for_function("(e) => e.scrollLeft > 0", arg=region.element_handle())

        form = page.locator(".risk-draft-panel")
        equity = form.get_by_role("textbox", name="Draft new portfolio starting equity USD")
        trade = form.get_by_role("textbox", name="Draft planned risk per trade percent")
        allocation = form.get_by_role("textbox", name="Draft maximum instrument allocation percent")
        loss = form.get_by_role("textbox", name="Draft daily loss shutdown percent")
        cadence = form.get_by_role("combobox", name="Draft rebalancing cadence")
        validate = form.get_by_role("button", name="Validate preview")
        reset = form.get_by_role("button", name="Reset local draft inputs only")

        def defaults():
            for control, value in ((equity, "100000"), (trade, "0.5"),
                                   (allocation, "10"), (loss, "2"), (cadence, "daily")):
                expect(control).to_have_value(value)

        defaults()
        for control, invalid in ((trade, "0.5001"), (allocation, "10.0001"),
                                 (loss, "2.0001"), (equity, "0")):
            control.fill(invalid)
            validate.click()
            expect(form.get_by_role("alert")).to_be_visible()
            expect(control).to_be_focused()
            expect(control).to_have_attribute("aria-invalid", "true")
            expect(form.locator(".draft-result")).to_have_count(0)
            reset.click()
            defaults()

        trade.fill("0.25")
        allocation.fill("5")
        loss.fill("1")
        equity.fill("25000")
        cadence.select_option("manual")
        validate.click()
        expect(form.get_by_role("status")).to_have_text("Validated local preview — NOT APPLIED")
        expect(form.get_by_text("Nothing was saved, sent, activated or scheduled.", exact=True)).to_be_visible()
        expect(form.get_by_role("table").get_by_role("row")).to_have_count(6)
        # A valid tightening proposal is still local: neither the displayed
        # reference values nor the unknown effective account state may change.
        expect(page.locator(".metrics .metric strong")).to_have_text(
            ["$100,000", "0.5%", "10.0%", "2.0%"]
        )
        expect(figures.get_by_text("Unavailable", exact=True)).to_have_count(8)
        expect(safety.locator("dd")).to_have_text([
            "UNKNOWN — not attested", "NOT VERIFIED", "NOT AVAILABLE",
            "NOT AVAILABLE", "NOT VERIFIED", "NOT AVAILABLE",
        ])
        expect(page.get_by_text("UNAVAILABLE — NOT ZERO POSITIONS.", exact=True)).to_be_visible()
        expect(page.get_by_text("NOT VERIFIED — NOT AN EMPTY JOURNAL.", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Unattended paper execution BLOCKED — P0 #42")).to_be_visible()
        trade.fill("0.3")
        expect(form.locator(".draft-result")).to_have_count(0)
        reset.click()
        defaults()
        expect(form.get_by_role("status")).to_have_text("Draft not validated or applied.")
        expect(figures.get_by_text("Unavailable", exact=True)).to_have_count(8)
        expect(page.get_by_text("UNKNOWN — not attested", exact=True)).to_be_visible()
        if width == 320:
            # Check that primary safety and form regions fit the viewport;
            # their intentionally scrollable tables may exceed their containers.
            for locator in (page.locator(".release-gate"), page.locator(".portfolio-monitor"), form):
                box = locator.bounding_box()
                assert box and box["x"] >= -1 and box["x"] + box["width"] <= width + 1, box
        assert sorted(api_reads) == sorted([POLICY_PATH, CAPS_PATH]), api_reads
        assert not prohibited, prohibited
        print(f"PASS: width={width}, reference={reference}")
    finally:
        context.close()


def main():
    if not (DIST / "index.html").is_file():
        raise SystemExit("Build frontend/dist with npm run build before browser checks.")
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(
        SimpleHTTPRequestHandler, directory=str(DIST)
    )) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    origin = f"http://127.0.0.1:{server.server_port}"
                    for width in (320, 1280):
                        for reference in ("verified", "unavailable"):
                            exercise(browser, origin, width, reference)
                    for reference in (
                        "looser-policy", "unexpected-revision", "live-enabled",
                        "partial-json", "wrong-media-type", "malformed-json",
                    ):
                        exercise(browser, origin, 320, reference)
                finally:
                    browser.close()
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
