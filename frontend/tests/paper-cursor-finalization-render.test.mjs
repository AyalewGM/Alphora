// M14: isolated synthetic presentation contract; not imported by App.
// Every attestation token is a mock premise supplied by an imagined independently
// accepted adapter. These are not wire fields, database checks or authorization.
import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const h = React.createElement;
const unavailable = "Unavailable — not verified";
const example = Object.freeze({
  cash: "$99,970.00", positions: "1 share", pnl: "−$0.01",
});
const empty = Object.freeze({
  cash: "$99,123.45", positions: "No positions", pnl: "$0.00",
});
const good = Object.freeze({
  compatibility: "attested", continuity: "attested",
  cursor: "attested", binding: "attested", snapshot: "current-attested",
  registry: "finalized", history: "nonempty", values: example,
});
function present(f = {}) {
  const compatible = f.compatibility === "attested";
  const concordant = compatible && f.continuity === "attested"
    && f.cursor === "attested" && f.binding === "attested";
  const isEmpty = f.history === "empty-attested" && f.registry === "none-attested";
  const isSettled = f.history === "nonempty" && f.registry === "finalized";
  const current = concordant && (isEmpty || isSettled)
    && f.snapshot === "current-attested" && f.values != null;
  return {
    portfolio: f.compatibility === "legacy-incompatible"
      ? "Portfolio unavailable — compatibility review required"
      : current ? "Current synthetic portfolio observation" : unavailable,
    settlement: current && isEmpty ? "Empty history — synthetic attestation"
      : current && isSettled ? "Scoped synthetic settlement evidence"
      : f.registry === "pending" && concordant && f.effect === "committed-attested"
        ? "Committed effect — finalization pending"
        : "Reconciliation required",
    cash: current ? f.values.cash : unavailable,
    positions: current ? f.values.positions : unavailable,
    pnl: current ? f.values.pnl : unavailable,
    halt: f.priorHalt === true
      ? "Last confirmed halt — historical evidence" : "Current halt not verified",
    exposure: "Not authorized",
  };
}
function MockCursorMonitor({ fixture }) {
  const p = present(fixture);
  const rows = [["Portfolio", p.portfolio], ["Settlement", p.settlement],
    ["Cash", p.cash], ["Positions", p.positions], ["P&L", p.pnl],
    ["Halt", p.halt], ["New exposure", p.exposure]];
  return h("section", { "aria-label": "Synthetic paper-only settlement monitor" },
    h("p", null, "Synthetic fixtures only — not actual financial observations"),
    h("dl", null, ...rows.map(([key, value]) => h("div", { key },
      h("dt", null, key), h("dd", null, value)))),
    h("p", { role: "status", "aria-atomic": "true" }, p.portfolio + ". " + p.settlement));
}
const render = f => renderToStaticMarkup(h(MockCursorMonitor, { fixture: f }));
function requireUnavailable(f) {
  const p = present(f);
  for (const key of ["cash", "positions", "pnl"]) assert.equal(p[key], unavailable);
  assert.equal(p.exposure, "Not authorized");
  const html = render(f);
  assert.doesNotMatch(html, /\$99,970|\$99,123|\$100,000|No positions/);
  assert.doesNotMatch(html, /<(?:button|input|form|select|a)(?:\s|>)/i);
}
test("M14: finalized registry does not override a mismatched cursor or scope", () => {
  for (const fault of [
    { cursor: "missing" }, { cursor: "wrong-sequence" },
    { cursor: "wrong-event" }, { cursor: "wrong-digest" },
    { binding: "wrong-session" }, { binding: "wrong-policy" },
    { continuity: "restored" }, { snapshot: "historical" },
  ]) {
    const f = { ...good, ...fault, priorHalt: true };
    requireUnavailable(f);
    assert.equal(present(f).settlement, "Reconciliation required");
    assert.equal(present(f).halt, "Last confirmed halt — historical evidence");
  }
});
test("M14: a committed effect pending registry finalization is not a current balance", () => {
  const f = { ...good, registry: "pending", effect: "committed-attested" };
  requireUnavailable(f);
  assert.equal(present(f).settlement, "Committed effect — finalization pending");
  const missing = { ...f, cursor: "missing" };
  requireUnavailable(missing);
  assert.equal(present(missing).settlement, "Reconciliation required");
  assert.doesNotMatch(render(missing), /No effect|Released|Retry/i);
});
test("M14: legacy incompatible and unattested empty histories are not empty portfolios", () => {
  const f = { ...good, history: "empty-attested", registry: "none-attested", values: empty };
  const legacy = { ...f, compatibility: "legacy-incompatible" };
  requireUnavailable(legacy);
  assert.match(present(legacy).portfolio, /compatibility review required/);
  requireUnavailable({ ...f, history: "empty-unverified" });
  requireUnavailable({ ...f, cursor: "missing" });
  assert.equal(present(f).cash, empty.cash);
  assert.equal(present(f).positions, empty.positions);
  assert.equal(present(f).settlement, "Empty history — synthetic attestation");
});
test("M14: scoped synthetic concordance never grants exposure or clears a halt", () => {
  const f = { ...good, priorHalt: true };
  const p = present(f);
  assert.equal(p.cash, example.cash);
  assert.equal(p.pnl, example.pnl);
  assert.equal(p.settlement, "Scoped synthetic settlement evidence");
  assert.equal(p.halt, "Last confirmed halt — historical evidence");
  assert.equal(p.exposure, "Not authorized");
  assert.match(render(f), /role="status" aria-atomic="true"/);
  assert.doesNotMatch(render(f), /halt cleared|execution ready/i);
});
