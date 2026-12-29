"""Mounted production-build browser checks. Synthetic reference GETs only.

Run from frontend: npm ci && npm run build
python -m pip install playwright==1.57.0
python -m playwright install chromium
python -m unittest discover -s browser_tests -v
No backend, broker, credentials, real account data or external browser traffic.
"""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit
import unittest

from playwright.sync_api import sync_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "dist"
POLICY = {
    "mode": "paper", "starting_virtual_equity": "100000",
    "max_planned_trade_risk_fraction": "0.005",
    "max_instrument_allocation_fraction": "0.10",
    "daily_loss_shutdown_fraction": "0.02", "rebalance_frequency": "daily",
}
CAPABILITIES = {
    "market": ["US_STOCKS", "US_ETFS"], "research_enabled": True,
    "paper_orders_enabled": False, "live_orders_enabled": False,
    "rebalance_frequency": "daily",
}
REFERENCES = {
    "/v1/risk/policy": POLICY, "/v1/system/capabilities": CAPABILITIES,
}


class MountedPaperMonitor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (DIST / "index.html").is_file():
            raise RuntimeError("Build the frontend first: npm run build")
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(DIST))
        )
        cls.addClassCleanup(cls.server.server_close)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.addClassCleanup(cls.thread.join, 5)
        cls.addClassCleanup(cls.server.shutdown)
        cls.origin = f"http://127.0.0.1:{cls.server.server_port}"
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def open_app(self, width=1280, invalid_reference=False, unexpected_reference_path=None,
                 reference_statuses=None):
        context = self.browser.new_context(
            viewport={"width": width, "height": 900}, service_workers="block"
        )
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(5000)
        forbidden, reference_reads, errors = [], [], []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route_request(route):
            request = route.request
            url = urlsplit(request.url)
            origin = f"{url.scheme}://{url.netloc}"
            if origin != self.origin or request.method != "GET":
                forbidden.append((request.method, request.url))
                route.abort()
            elif url.path in REFERENCES:
                reference_reads.append(url.path)
                payload = dict(REFERENCES[url.path])
                if invalid_reference and url.path == "/v1/system/capabilities":
                    payload["paper_orders_enabled"] = True
                if url.path == unexpected_reference_path:
                    # Deliberately unsupported fields, NOT a proposed account API.
                    payload["unexpected_test_only_account_claim"] = {
                        "marker": "UNTRUSTED_ACCOUNT_CANARY",
                        "available_cash": "98765.43", "guard": "CLEAR",
                        "settlement": "VERIFIED", "execution_authorized": True,
                        "loss_monitor": "UNTRUSTED_FRESHNESS_CANARY",
                        "loss_observed": False, "monitor_fresh": True,
                    }
                status_code = (reference_statuses or {}).get(url.path, 200)
                route.fulfill(status=status_code, json=payload)
            elif url.path == "/" or url.path.startswith("/assets/") or url.path == "/favicon.ico":
                route.continue_()
            else:
                forbidden.append((request.method, request.url))
                route.abort()

        context.route("**/*", route_request)
        page.goto(self.origin, wait_until="load")
        status = ("Offline preview — reference GET endpoints unavailable or unverified"
                  if invalid_reference or unexpected_reference_path
                  else "Reference GET checks passed — portfolio unverified")
        expect(page.get_by_text(status, exact=True)).to_be_visible()
        self.assertEqual(set(reference_reads), set(REFERENCES))
        self.addCleanup(lambda: self.assertEqual(errors, [], "Unhandled browser errors"))
        self.addCleanup(lambda: self.assertEqual(forbidden, [], "Unexpected browser requests"))
        return page, reference_reads

    def assert_disconnected_monitor(self, page):
        monitor = page.get_by_role("region", name="Paper portfolio monitor", exact=True)
        expect(monitor).to_be_visible()
        expect(page.get_by_role("heading", name="Unattended paper execution BLOCKED — P0 #42")).to_be_visible()
        expect(monitor.get_by_text("NO VERIFIED ACCOUNT SNAPSHOT", exact=True)).to_be_visible()
        expect(monitor.get_by_text("Unavailable", exact=True)).to_have_count(8)
        for term, value in (
            ("Emergency halt", "UNKNOWN — not attested"),
            ("Independent loss monitoring", "UNKNOWN — freshness not attested"),
            ("New-buy reconciliation guard", "UNKNOWN — not attested"),
            ("New buy admission authority", "UNKNOWN — not attested"),
            ("New sell admission authority", "UNKNOWN — not attested"),
            ("Reconciliation", "NOT VERIFIED"),
            ("Effective policy revision", "NOT AVAILABLE"),
            ("Effective policy receipt", "NOT AVAILABLE"),
            ("Session identity", "NOT VERIFIED"),
            ("Account snapshot as-of", "NOT AVAILABLE"),
        ):
            row = monitor.locator("dl > div").filter(
                has=page.get_by_text(term, exact=True)
            )
            expect(row.locator("dd")).to_have_text(value)
        expect(monitor.get_by_text("New buy and sell admission authority must be verified separately from the local guard. An accepted fill is not proof of completed settlement; this monitor cannot verify either admission or settlement.", exact=True)).to_be_visible()
        expect(monitor.get_by_text("No published halt does not prove loss monitoring is current or complete. A failed or stale loss observation leaves admission authority unverified.", exact=True)).to_be_visible()
        expect(monitor.get_by_text("UNAVAILABLE — NOT ZERO POSITIONS.", exact=True)).to_be_visible()
        expect(monitor.get_by_text("NOT VERIFIED — NOT AN EMPTY JOURNAL.", exact=True)).to_be_visible()
        return monitor

    def test_reference_gets_cannot_attest_an_account_or_clear_halt(self):
        page, _ = self.open_app()
        self.assert_disconnected_monitor(page)
        bad_page, _ = self.open_app(invalid_reference=True)
        self.assert_disconnected_monitor(bad_page)

    def test_unexpected_reference_account_claim_cannot_attest_settlement_or_authority(self):
        # Even an HTTP 200 from either known reference route cannot supply
        # account or execution authority. These are hostile extra fields,
        # not a mock of a future authenticated account schema.
        for path in REFERENCES:
            with self.subTest(path=path):
                page, reads = self.open_app(unexpected_reference_path=path)
                initial_reads = len(reads)
                monitor = self.assert_disconnected_monitor(page)
                expect(page.get_by_text(
                    "Reference GET checks passed — portfolio unverified", exact=True
                )).to_have_count(0)
                expect(monitor.get_by_text("UNTRUSTED_ACCOUNT_CANARY")).to_have_count(0)
                expect(monitor.get_by_text("UNTRUSTED_FRESHNESS_CANARY")).to_have_count(0)
                expect(monitor.get_by_text("98765.43")).to_have_count(0)
                settings = page.get_by_role("region", name="Draft paper-risk settings")
                settings.get_by_role("button", name="Validate preview").click()
                expect(settings.get_by_text(
                    "Validated local preview — NOT APPLIED", exact=True
                )).to_be_visible()
                self.assert_disconnected_monitor(page)
                self.assertEqual(len(reads), initial_reads)
                self.assertEqual(page.evaluate(
                    "() => [localStorage.length, sessionStorage.length]"
                ), [0, 0])

    def test_monitor_mobile_and_keyboard_table_navigation(self):
        for width in (320, 390, 768, 1024, 1280):
            with self.subTest(width=width):
                page, _ = self.open_app(width)
                monitor = self.assert_disconnected_monitor(page)
                self.assertTrue(monitor.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1"))
                positions = monitor.get_by_role("region", name="Positions and pending exposure table, horizontally scrollable")
                journal = monitor.get_by_role("region", name="Decision journal table, horizontally scrollable")
                positions.focus()
                expect(positions).to_be_focused()
                if width <= 390:
                    self.assertTrue(positions.evaluate("(el) => el.scrollWidth > el.clientWidth"))
                    positions.press("ArrowRight")
                    page.wait_for_function("(el) => el.scrollLeft > 0", arg=positions.element_handle())
                page.keyboard.press("Tab")
                expect(journal).to_be_focused()
                if width <= 390:
                    self.assertTrue(journal.evaluate("(el) => el.scrollWidth > el.clientWidth"))
                    journal.press("ArrowRight")
                    page.wait_for_function("(el) => el.scrollLeft > 0", arg=journal.element_handle())
                # Separate composed settings test checks document reflow; not whole-app WCAG conformance.

    def test_composed_settings_accessible_names_and_preview_reflow(self):
        for width in (320, 390, 768, 1024, 1280):
            with self.subTest(width=width):
                page, reads = self.open_app(width)
                initial_reads = len(reads)
                settings = page.get_by_role("region", name="Draft paper-risk settings")
                fields = (
                    ("textbox", "Starting capital for a new simulated portfolio (USD)", "startingEquityUsd", "100000"),
                    ("textbox", "Planned risk per trade (%)", "perTradePct", "0.5"),
                    ("textbox", "Maximum per-instrument allocation (%)", "allocationPct", "10"),
                    ("textbox", "Daily-loss shutdown (%)", "dailyLossPct", "2"),
                    ("combobox", "Rebalancing cadence", "rebalanceFrequency", "daily"),
                )
                for role, label, name, default in fields:
                    field = settings.get_by_role(role, name=label, exact=True)
                    expect(field).to_have_attribute("name", name)
                    expect(field).to_have_value(default)
                def assert_reflow():
                    self.assertTrue(page.evaluate(
                        "() => document.documentElement.scrollWidth <= innerWidth + 1"
                    ), "Whole document overflows at width %s" % width)
                    self.assertTrue(settings.evaluate(
                        "(el) => el.scrollWidth <= el.clientWidth + 1"
                    ), "Settings panel overflows at width %s" % width)
                assert_reflow()
                risk = settings.get_by_role("textbox", name="Planned risk per trade (%)", exact=True)
                validate = settings.get_by_role("button", name="Validate preview")
                risk.fill("0.5001")
                validate.click()
                expect(risk).to_be_focused()
                expect(risk).to_have_attribute("aria-invalid", "true")
                expect(risk).to_have_attribute("aria-describedby", "draft-limit-note draft-error")
                expect(settings.get_by_role("alert")).to_be_visible()
                risk.fill("0.25")
                starting = settings.get_by_role("textbox", name="Starting capital for a new simulated portfolio (USD)", exact=True)
                starting.fill("123456789012345678.12")
                validate.click()
                expect(settings.get_by_text("Validated local preview — NOT APPLIED", exact=True)).to_be_visible()
                expect(settings.get_by_text("Fee and slippage cost basis not yet finalized. Planned risk is not a guaranteed realized-loss limit.", exact=True)).to_be_visible()
                assert_reflow()
                region = settings.get_by_role("region", name="Draft risk comparison table, horizontally scrollable")
                region.focus()
                expect(region).to_be_focused()
                if width <= 390:
                    self.assertTrue(region.evaluate("(el) => el.scrollWidth > el.clientWidth"))
                    region.press("ArrowRight")
                    page.wait_for_function("(el) => el.scrollLeft > 0", arg=region.element_handle())
                settings.get_by_role("button", name="Reset local draft inputs only").click()
                expect(starting).to_have_value("100000")
                expect(risk).to_have_value("0.5")
                expect(region).to_have_count(0)
                assert_reflow()
                self.assertEqual(len(reads), initial_reads)
                self.assertEqual(page.evaluate("() => [localStorage.length, sessionStorage.length]"), [0, 0])
                self.assert_disconnected_monitor(page)

    def test_invalid_field_has_accessible_error_at_focus_event(self):
        page, reads = self.open_app()
        initial_reads = len(reads)
        settings = page.get_by_role("region", name="Draft paper-risk settings")
        risk = settings.get_by_role("textbox", name="Planned risk per trade (%)", exact=True)
        validate = settings.get_by_role("button", name="Validate preview")
        risk.fill("0.5001")
        # Record the DOM synchronously at the focus event, not after React
        # has had another chance to commit a pending update.
        page.evaluate("""() => {
            window.validationFocusEvents = [];
            document.addEventListener('focusin', event => {
                if (event.target.name !== 'perTradePct') return;
                const error = document.getElementById('draft-error');
                window.validationFocusEvents.push({
                    invalid: event.target.getAttribute('aria-invalid'),
                    describedBy: event.target.getAttribute('aria-describedby'),
                    error: error?.textContent ?? ''
                });
            });
        }""")
        for attempt in range(2):
            validate.focus()
            validate.press("Enter")
            expect(risk).to_be_focused()
            observed = page.evaluate("() => window.validationFocusEvents")
            self.assertEqual(len(observed), attempt + 1)
            self.assertEqual(observed[-1]["invalid"], "true")
            self.assertEqual(observed[-1]["describedBy"], "draft-limit-note draft-error")
            self.assertTrue(observed[-1]["error"].strip())
        risk.fill("0.25")
        validate.click()
        expect(risk).to_have_attribute("aria-invalid", "false")
        expect(settings.get_by_role("alert")).to_have_count(0)
        expect(settings.get_by_text("Validated local preview — NOT APPLIED", exact=True)).to_be_visible()
        self.assertEqual(len(reads), initial_reads)
        self.assert_disconnected_monitor(page)

    def test_local_proposal_rejects_looser_limits_and_never_applies(self):
        page, reads = self.open_app()
        initial_reads = len(reads)
        settings = page.get_by_role("region", name="Draft paper-risk settings")
        inputs = {
            name: settings.locator(f'[name="{name}"]')
            for name in ("startingEquityUsd", "perTradePct", "allocationPct", "dailyLossPct", "rebalanceFrequency")
        }
        for name, default in (("startingEquityUsd", "100000"), ("perTradePct", "0.5"),
                              ("allocationPct", "10"), ("dailyLossPct", "2"),
                              ("rebalanceFrequency", "daily")):
            expect(inputs[name]).to_have_value(default)
        validate = settings.get_by_role("button", name="Validate preview")
        for name, rejected, default in (("perTradePct", "0.5001", "0.5"),
                                        ("allocationPct", "10.0001", "10"),
                                        ("dailyLossPct", "2.0001", "2")):
            inputs[name].fill(rejected)
            validate.click()
            expect(settings.get_by_role("alert")).to_be_visible()
            expect(inputs[name]).to_be_focused()
            expect(inputs[name]).to_have_attribute("aria-invalid", "true")
            expect(settings.get_by_text("Validated local preview — NOT APPLIED", exact=True)).to_have_count(0)
            inputs[name].fill(default)
        inputs["startingEquityUsd"].fill("120000")
        inputs["perTradePct"].fill("0.25")
        validate.click()
        expect(settings.get_by_text("Validated local preview — NOT APPLIED", exact=True)).to_be_visible()
        expect(settings.get_by_text("Local comparison only — NOT EFFECTIVE POLICY", exact=True)).to_be_visible()
        expect(settings.get_by_text("Nothing was saved, sent, activated or scheduled.", exact=True)).to_be_visible()
        self.assert_disconnected_monitor(page)
        settings.get_by_role("button", name="Reset local draft inputs only").click()
        expect(inputs["startingEquityUsd"]).to_have_value("100000")
        expect(inputs["perTradePct"]).to_have_value("0.5")
        expect(settings.get_by_text("Validated local preview — NOT APPLIED", exact=True)).to_have_count(0)
        self.assertEqual(len(reads), initial_reads)
        self.assertEqual(page.evaluate("() => [localStorage.length, sessionStorage.length]"), [0, 0])
        self.assert_disconnected_monitor(page)


    def test_reload_discards_local_preview_without_attesting_execution_authority(self):
        # Browser reload is not backend restart recovery. Even successful
        # reference checks on a fresh document cannot carry execution authority
        # or make a previously validated local proposal an effective revision.
        page, reads = self.open_app()
        settings = page.get_by_role("region", name="Draft paper-risk settings")
        settings.locator('[name="startingEquityUsd"]').fill("120000")
        settings.locator('[name="perTradePct"]').fill("0.25")
        settings.get_by_role("button", name="Validate preview").click()
        expect(settings.get_by_text(
            "Validated local preview — NOT APPLIED", exact=True
        )).to_be_visible()
        self.assert_disconnected_monitor(page)
        initial_reads = len(reads)
        self.assertEqual(page.evaluate(
            "() => [localStorage.length, sessionStorage.length]"
        ), [0, 0])

        page.reload(wait_until="load")
        expect(page.get_by_text(
            "Reference GET checks passed — portfolio unverified", exact=True
        )).to_be_visible()
        self.assertEqual(set(reads[initial_reads:]), set(REFERENCES))
        for name, default in (
            ("startingEquityUsd", "100000"), ("perTradePct", "0.5"),
            ("allocationPct", "10"), ("dailyLossPct", "2"),
            ("rebalanceFrequency", "daily"),
        ):
            expect(settings.locator(f'[name="{name}"]')).to_have_value(default)
        expect(settings.get_by_text(
            "Draft not validated or applied.", exact=True
        )).to_be_visible()
        expect(settings.get_by_text(
            "Validated local preview — NOT APPLIED", exact=True
        )).to_have_count(0)
        expect(settings.get_by_role(
            "region", name="Draft risk comparison table, horizontally scrollable"
        )).to_have_count(0)
        self.assert_disconnected_monitor(page)
        self.assertEqual(page.evaluate(
            "() => [localStorage.length, sessionStorage.length]"
        ), [0, 0])


    def test_every_draft_edit_invalidates_previous_preview(self):
        # A validated comparison belongs only to the exact local draft.
        # Editing any field, including cadence, must remove that comparison
        # immediately, without applying or silently restoring prior values.
        page, reads = self.open_app(width=390)
        initial_reads = len(reads)
        settings = page.get_by_role("region", name="Draft paper-risk settings")
        validate = settings.get_by_role("button", name="Validate preview")
        status = settings.get_by_role("status")
        comparison = settings.get_by_role(
            "region", name="Draft risk comparison table, horizontally scrollable"
        )
        for name, changed in (
            ("startingEquityUsd", "120000"),
            ("perTradePct", "0.25"),
            ("allocationPct", "8"),
            ("dailyLossPct", "1"),
            ("rebalanceFrequency", "weekly"),
        ):
            with self.subTest(field=name):
                validate.focus()
                validate.press("Enter")
                expect(status).to_have_text("Validated local preview — NOT APPLIED")
                expect(comparison).to_be_visible()
                control = settings.locator(f'[name="{name}"]')
                if name == "rebalanceFrequency":
                    control.select_option(changed)
                else:
                    control.fill(changed)
                expect(control).to_have_value(changed)
                expect(status).to_have_text("Draft not validated or applied.")
                expect(comparison).to_have_count(0)
                expect(settings.get_by_text(
                    "Local comparison only — NOT EFFECTIVE POLICY", exact=True
                )).to_have_count(0)
                self.assert_disconnected_monitor(page)
                self.assertEqual(len(reads), initial_reads)
                self.assertEqual(page.evaluate(
                    "() => [localStorage.length, sessionStorage.length]"
                ), [0, 0])

        # Only explicit validation creates a new inert comparison.
        validate.focus()
        validate.press("Enter")
        expect(status).to_have_text("Validated local preview — NOT APPLIED")
        expect(comparison).to_be_visible()
        self.assert_disconnected_monitor(page)
        self.assertEqual(len(reads), initial_reads)
        self.assertEqual(page.evaluate(
            "() => [localStorage.length, sessionStorage.length]"
        ), [0, 0])


    def test_reference_partial_response_after_reload_never_reuses_previous_status(self):
        # HTTP 206 with an otherwise valid fixture must not inherit the
        # previous successful reference check. Only the two existing mocked
        # GETs are used; this is not an authenticated financial API.
        for path in REFERENCES:
            with self.subTest(path=path):
                statuses = {}
                page, reads = self.open_app(reference_statuses=statuses)
                settings = page.get_by_role("region", name="Draft paper-risk settings")
                risk = settings.locator('[name="perTradePct"]')
                validate = settings.get_by_role("button", name="Validate preview")
                risk.fill("0.25")
                validate.click()
                expect(settings.get_by_role("status")).to_have_text(
                    "Validated local preview — NOT APPLIED"
                )
                self.assert_disconnected_monitor(page)

                statuses[path] = 206
                initial_reads = len(reads)
                page.reload(wait_until="load")
                expect(page.get_by_text(
                    "Offline preview — reference GET endpoints unavailable or unverified",
                    exact=True
                )).to_be_visible()
                expect(page.get_by_text(
                    "Reference GET checks passed — portfolio unverified", exact=True
                )).to_have_count(0)
                self.assertEqual(set(reads[initial_reads:]), set(REFERENCES))
                expect(risk).to_have_value("0.5")
                expect(settings.get_by_role("status")).to_have_text(
                    "Draft not validated or applied."
                )
                self.assert_disconnected_monitor(page)

                # Validation during the outage remains strictly local.
                initial_reads = len(reads)
                risk.fill("0.25")
                validate.focus()
                validate.press("Enter")
                expect(settings.get_by_role("status")).to_have_text(
                    "Validated local preview — NOT APPLIED"
                )
                self.assertEqual(len(reads), initial_reads)
                self.assert_disconnected_monitor(page)

                # Recovery of reference checks is not recovery of account
                # authority, and does not restore the outage's local preview.
                statuses.clear()
                page.reload(wait_until="load")
                expect(page.get_by_text(
                    "Reference GET checks passed — portfolio unverified", exact=True
                )).to_be_visible()
                self.assertEqual(set(reads[initial_reads:]), set(REFERENCES))
                expect(risk).to_have_value("0.5")
                expect(settings.get_by_role("status")).to_have_text(
                    "Draft not validated or applied."
                )
                self.assert_disconnected_monitor(page)
                self.assertEqual(page.evaluate(
                    "() => [localStorage.length, sessionStorage.length]"
                ), [0, 0])


if __name__ == "__main__":
    unittest.main()
