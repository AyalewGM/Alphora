// Synthetic display-state prototype only; not imported by the app.
// These fixture tokens are not backend fields, a wire schema, or evidence
// verification. A future reviewed adapter must establish every fact separately.
import test from "node:test";
import assert from "node:assert/strict";

const label = (value, choices, fallback) =>
  typeof value === "string" && Object.hasOwn(choices, value) ? choices[value] : fallback;

function present(fixture = {}) {
  return {
    attempt: label(fixture.attempt, {
      stale: "Entry refused — account observation stale",
      pending: "Entry outcome unresolved",
    }, "Entry outcome not verified"),
    order: label(fixture.order, {
      absent: "No order created for this attempt — verified",
      claimed: "Dispatch claimed — outcome unresolved",
      rejected: "Rejected — verified",
      filled: "Simulated fill recorded — verified",
    }, "Order outcome not verified"),
    reservation: label(fixture.reservation, {
      held: "Held — release pending verification",
      released: "Released — verified for this reservation",
    }, "Reservation status not verified"),
    settlement: label(fixture.settlement, {
      settled: "Accounting settlement verified",
      pending: "Settlement pending verification",
    }, "Settlement not verified"),
    observation: fixture.observation === "current"
      ? "Current account observation verified" : "Current account observation unavailable",
    reconciliation: label(fixture.reconciliation, {
      complete: "Reconciliation verified for this observation",
      checking: "Reconciliation pending — execution guarded",
    }, "Current reconciliation not verified"),
    loss: label(fixture.loss, {
      incomplete: "Daily-loss evaluation not completed",
      breach: "Daily-loss threshold breach verified",
    }, "Daily-loss evaluation not verified"),
    halt: fixture.halt === "durable" ? "Confirmed durable halt"
      : fixture.priorHalt === true ? "Unknown — last historical halt confirmed" : "Unknown",
  };
}

test("stale admission refusal is not an order, loss halt, or current mark", () => {
  const v = present({ attempt: "stale", order: "absent", loss: "incomplete" });
  assert.equal(v.attempt, "Entry refused — account observation stale");
  assert.equal(v.order, "No order created for this attempt — verified");
  assert.equal(v.loss, "Daily-loss evaluation not completed");
  assert.equal(v.halt, "Unknown");
  assert.equal(v.observation, "Current account observation unavailable");
  assert.equal(v.reservation, "Reservation status not verified");
});

test("a later reconciliation cannot rewrite the historical refusal", () => {
  const history = { attempt: "stale", order: "absent", loss: "incomplete" };
  const before = present(history);
  const after = present({ ...history, observation: "current", reconciliation: "complete" });
  for (const key of ["attempt", "order", "loss"]) assert.equal(after[key], before[key]);
  assert.equal(after.reconciliation, "Reconciliation verified for this observation");
  assert.equal(after.halt, "Unknown");
});

test("terminal rejection and retained or released reservation are orthogonal", () => {
  const before = present({ order: "rejected", reservation: "held" });
  const after = present({ order: "rejected", reservation: "released" });
  assert.equal(before.order, "Rejected — verified");
  assert.equal(after.order, before.order);
  assert.equal(before.reservation, "Held — release pending verification");
  assert.equal(after.reservation, "Released — verified for this reservation");
  assert.equal(after.reconciliation, "Current reconciliation not verified");
});

test("a reconciliation completion is not a dispatch receipt or settlement", () => {
  const v = present({ order: "claimed", reconciliation: "complete", reservation: "held" });
  assert.equal(v.order, "Dispatch claimed — outcome unresolved");
  assert.equal(v.reservation, "Held — release pending verification");
  assert.equal(v.settlement, "Settlement not verified");
});

test("verified fill survives failed reconciliation without invented settlement", () => {
  const v = present({ order: "filled", settlement: "pending", priorHalt: true });
  assert.equal(v.order, "Simulated fill recorded — verified");
  assert.equal(v.settlement, "Settlement pending verification");
  assert.equal(v.reconciliation, "Current reconciliation not verified");
  assert.equal(v.halt, "Unknown — last historical halt confirmed");
});

test("guarded reconciliation and durable halt require separate fixture facts", () => {
  const guarded = present({ reconciliation: "checking" });
  assert.equal(guarded.reconciliation, "Reconciliation pending — execution guarded");
  assert.equal(guarded.halt, "Unknown");
  const halted = present({ halt: "durable", loss: "breach" });
  assert.equal(halted.halt, "Confirmed durable halt");
  assert.equal(halted.loss, "Daily-loss threshold breach verified");
  assert.equal(halted.reconciliation, "Current reconciliation not verified");
});

test("unrecognized synthetic tokens and missing evidence never become clearance", () => {
  assert.deepEqual(present({ attempt: "toString", order: "__proto__", reservation: "clear",
    settlement: "clear", reconciliation: "FATAL", observation: "fresh timestamp",
    loss: "clear", halt: "clear", priorHalt: "true" }), present());
  assert.deepEqual(present({ attempt: ["stale"], order: ["absent"],
    reservation: { toString: () => "held" } }), present());
  assert.equal(present({ priorHalt: true }).halt, "Unknown — last historical halt confirmed");
});
