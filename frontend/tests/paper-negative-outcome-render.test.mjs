// Synthetic presentation prototype, not imported by App. These facts are
// pre-attested fixture premises, not API fields, trust checks or authorization.
// #245 pending/negative evidence and #247 client-key conflict.
import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const h = React.createElement;
const unknown = "Not verified";
const unavailable = "Unavailable — reconciliation required";
function present(f = {}) {
  const trusted = f.continuity === "attested";
  const finalized = trusted && f.finalization === "attested" &&
    (f.outcome === "no-effect" || f.outcome === "effect");
  const current = finalized && f.snapshot === "current-attested";
  const outcome = !trusted ? unknown
    : f.outcome === "conflict" ? "Client identity conflict — outcome unresolved"
    : f.outcome === "no-effect" ? "No effect — authoritative synthetic proof"
    : f.outcome === "effect" ? "Effect recorded — synthetic receipt"
    : "Outcome unresolved — no authoritative terminal proof";
  return {
    outcome,
    finalization: finalized ? "Synthetic finalization attested"
      : "Reconciliation required",
    reservation: trusted && f.reservation === "held" ? "Held — verified"
      : finalized && f.reservation === "released" ? "Released — separately verified"
      : unknown,
    current: current ? "Current synthetic snapshot verified" : unavailable,
    history: f.historical === true ? "Prior receipt — historical acknowledgment only" : unknown,
    guard: trusted && f.guard === "fatal" ? "FATAL — reconciliation guarded" : unknown,
    halt: trusted && f.halt === "durable" ? "Durable halt confirmed"
      : f.priorHalt === true ? "Unknown — last historical halt confirmed" : "Unknown",
    exposure: "Not authorized",
  };
}
function MockOutcome({ fixture }) {
  const p = present(fixture);
  const rows = [["Outcome", p.outcome], ["Finalization", p.finalization],
    ["Reservation", p.reservation], ["Current financial observation", p.current],
    ["Historical receipt", p.history], ["Reconciliation guard", p.guard],
    ["Daily halt", p.halt], ["New exposure", p.exposure]];
  return h("section", { "aria-label": "Synthetic paper-only outcome fixture" },
    h("p", null, "Not actual account data. No execution authority."),
    h("dl", null, ...rows.map(([key, value]) => h("div", { key },
      h("dt", null, key), h("dd", null, value)))),
    h("p", { role: "status", "aria-atomic": "true" }, p.outcome + ". " + p.finalization));
}
const render = f => renderToStaticMarkup(h(MockOutcome, { fixture: f }));

test("M12: missing local receipt does not distinguish no effect from an unobserved effect", () => {
  const common = { continuity: "attested", reservation: "held", priorHalt: true };
  // Hidden reality is intentionally not a presentation fact.
  const a = present({ ...common, hiddenReality: "no effect" });
  const b = present({ ...common, hiddenReality: "effect incurred" });
  assert.deepEqual(a, b);
  assert.match(a.outcome, /unresolved/);
  assert.equal(a.current, unavailable);
  assert.equal(a.reservation, "Held — verified");
  assert.equal(a.halt, "Unknown — last historical halt confirmed");
});

test("M12: client identity conflict remains unresolved, even after a rejection-shaped reply", () => {
  const f = { continuity: "attested", outcome: "conflict", reservation: "held",
    guard: "fatal", halt: "durable", finalization: "attested", snapshot: "current-attested" };
  const p = present(f);
  assert.match(p.outcome, /conflict — outcome unresolved/);
  assert.equal(p.finalization, "Reconciliation required");
  assert.equal(p.current, unavailable);
  assert.equal(p.reservation, "Held — verified");
  assert.equal(p.guard, "FATAL — reconciliation guarded");
  assert.equal(p.halt, "Durable halt confirmed");
  assert.equal(p.exposure, "Not authorized");
  assert.doesNotMatch(render(f), /Rejected — verified|Released|halt cleared/i);
});

test("M13: authoritative negative proof is not finalization or reservation release", () => {
  const f = { continuity: "attested", outcome: "no-effect", reservation: "released",
    snapshot: "current-attested" };
  const pending = present(f);
  assert.match(pending.outcome, /authoritative synthetic proof/);
  assert.equal(pending.reservation, unknown);
  assert.equal(pending.current, unavailable);
  const finalized = present({ ...f, finalization: "attested", halt: "durable" });
  assert.equal(finalized.reservation, "Released — separately verified");
  assert.equal(finalized.current, "Current synthetic snapshot verified");
  assert.equal(finalized.halt, "Durable halt confirmed");
  assert.equal(finalized.exposure, "Not authorized");
});

test("M13: exact historical receipt cannot finalize a newer pending operation", () => {
  const p = present({ continuity: "attested", historical: true, reservation: "held",
    snapshot: "current-attested", halt: "durable" });
  assert.equal(p.history, "Prior receipt — historical acknowledgment only");
  assert.match(p.outcome, /unresolved/);
  assert.equal(p.current, unavailable);
  assert.equal(p.reservation, "Held — verified");
  assert.equal(p.halt, "Durable halt confirmed");
});

test("missing continuity suppresses current claims; status markup is read-only", () => {
  const f = { continuity: "restored", outcome: "no-effect", finalization: "attested",
    reservation: "released", snapshot: "current-attested", guard: "fatal", historical: true };
  const p = present(f);
  for (const key of ["outcome", "reservation", "guard"]) assert.equal(p[key], unknown);
  assert.equal(p.current, unavailable);
  assert.equal(p.history, "Prior receipt — historical acknowledgment only");
  const html = render(f);
  assert.match(html, /role="status" aria-atomic="true"/);
  assert.match(html, /Not actual account data/);
  assert.doesNotMatch(html, /<(?:button|input|form|select|a)(?:\s|>)/i);
});
