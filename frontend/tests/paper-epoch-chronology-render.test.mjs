// M10/M11: synthetic presentation prototype ONLY. Not imported by App.
// The named tokens below are preselected mock facts, NOT wire fields,
// trust validation, accounting, authorization, or execution prerequisites.
// A future independently reviewed adapter must attest each fact separately.
import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const h = React.createElement;
const unknown = "UNKNOWN — not attested";
const unavailable = "Unavailable — not verified";
const blocked = "Not authorized";
const reference = Object.freeze({ cash: "$94,620", shares: "100",
  basis: "$5,340", realized: "−$40.00" }); // chronological, before fees, synthetic
function present(fixture = {}) {
  const chronological = fixture.chronology === "attested";
  // Trust is an external mock premise, not determined by matching CLEAR rows,
  // an epoch identifier, successful response, or the passage of time.
  const trusted = fixture.continuity === "attested";
  const totals = trusted && fixture.totals === "attested";
  const basis = totals && chronological;
  const protection = !trusted ? unknown :
    fixture.epoch === "veto" ? "Veto confirmed" :
    fixture.epoch === "poisoned" ? "Owner poisoned — blocked" :
    fixture.epoch === "cold-active" ? "Previous active owner — restart blocked" :
    fixture.epoch === "prerequisite-only" ? "Prerequisite only — not authorization" :
    unknown;
  return {
    cash: totals ? reference.cash : unavailable,
    shares: totals ? reference.shares : unavailable,
    basis: basis ? reference.basis : unavailable,
    realized: basis ? reference.realized : unavailable,
    reconciliation: basis && fixture.reconciliation === "attested"
      ? "Synthetic reconciliation attested" : "NOT VERIFIED",
    protection,
    history: fixture.priorVeto === true ? "Previously attested veto — historical only" : "Unavailable",
    exposure: blocked,
    cadence: "Daily — proposal only",
  };
}
function MockMonitor({ fixture }) {
  const p = present(fixture);
  const rows = [
    ["Cash", p.cash], ["Shares", p.shares], ["Remaining cost basis", p.basis],
    ["Realized P&L", p.realized], ["Reconciliation", p.reconciliation],
    ["Current protection", p.protection], ["Historical protection", p.history],
    ["New exposure", p.exposure], ["Rebalancing", p.cadence],
  ];
  return h("section", { "aria-label": "Synthetic paper-only monitor" },
    h("p", null, "Synthetic fixture — not actual account data"),
    h("dl", null, ...rows.map(([key, value]) => h("div", { key },
      h("dt", null, key), h("dd", null, value)))),
    h("p", { role: "status" }, p.protection));
}
const render = fixture => renderToStaticMarkup(h(MockMonitor, { fixture }));

test("M10: matching cash and shares do not establish settlement chronology", () => {
  for (const chronology of [undefined, "missing", "grouped", "conflicting", "duplicate"]) {
    const f = { totals: "attested", chronology, reconciliation: "attested", continuity: "attested" };
    const p = present(f);
    assert.equal(p.cash, "$94,620");
    assert.equal(p.shares, "100");
    assert.equal(p.basis, unavailable);
    assert.equal(p.realized, unavailable);
    assert.equal(p.reconciliation, "NOT VERIFIED");
    const html = render(f);
    assert.ok(html.includes("<dt>Remaining cost basis</dt><dd>Unavailable"));
    assert.ok(html.includes("<dt>Realized P&amp;L</dt><dd>Unavailable"));
    assert.ok(!html.includes("$5,214.29"));
    assert.ok(!html.includes("165.71"));
  }
});
test("M10: independently supplied synthetic chronology can display basis, not authorization", () => {
  const p = present({ totals: "attested", chronology: "attested",
    reconciliation: "attested", continuity: "attested" });
  assert.equal(p.basis, "$5,340");
  assert.equal(p.realized, "−$40.00");
  assert.equal(p.reconciliation, "Synthetic reconciliation attested");
  assert.equal(p.exposure, blocked);
  assert.equal(p.cadence, "Daily — proposal only");
});
test("M11: matching CLEAR, ACTIVE or veto without protected continuity is unknown", () => {
  for (const continuity of [undefined, "stale", "restored", "untrusted"]) {
    for (const epoch of ["clear", "cold-active", "veto", "prerequisite-only"]) {
      const p = present({ continuity, epoch, priorVeto: true, chronology: "attested",
        totals: "attested", reconciliation: "attested" });
      assert.equal(p.protection, unknown);
      assert.equal(p.cash, unavailable);
      assert.equal(p.basis, unavailable);
      assert.equal(p.realized, unavailable);
      assert.equal(p.history, "Previously attested veto — historical only");
      assert.equal(p.reconciliation, "NOT VERIFIED");
      assert.equal(p.exposure, blocked);
    }
  }
});
test("M11: trusted cold active, poisoned owner and veto have distinct labels", () => {
  for (const [epoch, expected] of [
    ["cold-active", "Previous active owner — restart blocked"],
    ["poisoned", "Owner poisoned — blocked"],
    ["veto", "Veto confirmed"],
    ["prerequisite-only", "Prerequisite only — not authorization"],
  ]) {
    const f = { continuity: "attested", epoch };
    const html = render(f);
    assert.equal(present(f).protection, expected);
    assert.ok(html.includes('<p role="status">' + expected + '</p>'));
    assert.equal(present(f).exposure, blocked);
  }
});
test("M11: missing and unrecognized evidence stays unavailable and read-only", () => {
  for (const f of [{}, { continuity: "attested", epoch: "unknown-enum",
    totals: true, chronology: true, reconciliation: true }]) {
    const p = present(f);
    assert.equal(p.cash, unavailable);
    assert.equal(p.shares, unavailable);
    assert.equal(p.basis, unavailable);
    assert.equal(p.realized, unavailable);
    assert.equal(p.protection, unknown);
    assert.equal(p.reconciliation, "NOT VERIFIED");
    const html = render(f);
    assert.ok(html.includes('aria-label="Synthetic paper-only monitor"'));
    assert.ok(html.includes("Synthetic fixture — not actual account data"));
    assert.ok(!/<(?:button|input|form|select|a)(?:\s|>)/i.test(html));
  }
});
