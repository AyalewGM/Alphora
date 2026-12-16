// Synthetic read-only React rendering fixtures for #197 and #198.
// Not imported by the app. Labels below are preselected test facts, not
// backend fields, evidence verification, financial decisions or a wire schema.
import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const h = React.createElement;
const unknown = "Not verified";
const base = Object.freeze({
  admission: unknown,
  order: unknown,
  dispatch: unknown,
  reservation: unknown,
  acknowledgement: unknown,
  historical: unknown,
  settlement: unknown,
  halt: "Unknown",
});

function AttemptReceiptMock({ fixture }) {
  const facts = { ...base, ...fixture };
  const rows = [
    ["Admission", facts.admission],
    ["Current order status", facts.order],
    ["Dispatch evidence", facts.dispatch],
    ["Reservation", facts.reservation],
    ["Acknowledgement evidence", facts.acknowledgement],
    ["Historical order evidence", facts.historical],
    ["Accounting settlement", facts.settlement],
    ["Current halt", facts.halt],
  ];
  return h("section", { "aria-label": "Synthetic paper-only order evidence" },
    h("h2", null, "Paper only — synthetic order fixture"),
    h("p", null, "Not connected to an account. No execution authority."),
    h("dl", null, rows.map(([label, value]) =>
      h("div", { key: label }, h("dt", null, label), h("dd", null, value)))));
}

const render = fixture => renderToStaticMarkup(h(AttemptReceiptMock, { fixture }));
const includes = (html, label, value) =>
  assert.ok(html.includes(`<dt>${label}</dt><dd>${value}</dd>`), label);

test("pre-claim refusal with an existing intent is not pre-intent refusal", () => {
  const html = render({
    admission: "Dispatch blocked — intent created",
    order: "Created — verified",
    dispatch: "No dispatch for this attempt — verified",
    reservation: "Held — release pending verification",
  });
  includes(html, "Admission", "Dispatch blocked — intent created");
  includes(html, "Current order status", "Created — verified");
  includes(html, "Dispatch evidence", "No dispatch for this attempt — verified");
  includes(html, "Reservation", "Held — release pending verification");
  includes(html, "Current halt", "Unknown");
  assert.doesNotMatch(html, /No order created|Cancelled|Rejected|retry permitted|halt cleared/i);
});

test("CREATED without separate dispatch evidence cannot establish no dispatch", () => {
  const html = render({ order: "Created — verified" });
  includes(html, "Dispatch evidence", unknown);
  includes(html, "Reservation", unknown);
  assert.doesNotMatch(html, /No dispatch|Released/);
});

test("matching late ACK replay preserves advanced status instead of rewinding", () => {
  for (const state of ["Partially filled", "Filled", "Cancel pending", "Cancelled", "Expired", "Rejected"]) {
    const latest = `${state} — verified`;
    const before = render({ order: latest });
    const after = render({
      order: latest,
      acknowledgement: "Original acknowledgement matched — replay only",
    });
    includes(before, "Current order status", latest);
    includes(after, "Current order status", latest);
    includes(after, "Acknowledgement evidence", "Original acknowledgement matched — replay only");
    includes(after, "Accounting settlement", unknown);
    includes(after, "Reservation", unknown);
    assert.doesNotMatch(after, /Current order status<\/dt><dd>Acknowledged/);
  }
});

test("conflicting or missing ACK evidence is not a new acknowledgement", () => {
  for (const ack of ["Conflicting acknowledgement — unverified", unknown]) {
    const html = render({
      acknowledgement: ack,
      historical: "Filled — last verified historical status",
    });
    includes(html, "Acknowledgement evidence", ack);
    includes(html, "Current order status", unknown);
    includes(html, "Historical order evidence", "Filled — last verified historical status");
    includes(html, "Accounting settlement", unknown);
    includes(html, "Current halt", "Unknown");
  }
});

test("semantic read-only markup labels each separate fact and escapes fixture text", () => {
  const html = render({ historical: "<script>fixture</script>" });
  assert.match(html, /Paper only — synthetic order fixture/);
  assert.match(html, /<dl>/);
  assert.match(html, /<dt>Historical order evidence<\/dt><dd>&lt;script&gt;fixture&lt;\/script&gt;<\/dd>/);
  assert.doesNotMatch(html, /<script|<(?:button|input|form|select|a)(?:\s|>)/i);
});
