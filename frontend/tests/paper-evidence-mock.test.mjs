// Isolated presentation prototype for #175 M01/M02/M03/M06/M09.
// NOT imported by the application. This is not a wire schema, validation,
// account source, financial engine, or proof of backend attestation.
// Every label is supplied by an explicit synthetic fixture; no arithmetic,
// network, persistence, or state-changing controls exist here.
import test from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const h = React.createElement;
const unavailable = "Unavailable — not verified";

function EvidenceMock({ equity, historical, halt, reconciliation, journal }) {
  return h("section", { "aria-label": "Synthetic paper-only evidence preview" },
    h("h2", null, "Paper only — synthetic presentation fixture"),
    h("p", null, "Not connected to an account. No execution authority."),
    h("dl", null,
      h("dt", null, "Current equity"), h("dd", null, equity),
      h("dt", null, "Last verified historical equity"), h("dd", null, historical),
      h("dt", null, "Current halt"), h("dd", null, halt),
      h("dt", null, "Reconciliation"), h("dd", null, reconciliation)),
    h("table", null,
      h("caption", null, "Synthetic decision journal"),
      h("thead", null, h("tr", null,
        ...["Phase", "Policy revision", "Evidence verdict"].map(label =>
          h("th", { key: label, scope: "col" }, label)))),
      h("tbody", null, journal.length
        ? journal.map(([phase, revision, verdict]) =>
          h("tr", { key: phase }, h("th", { scope: "row" }, phase),
            h("td", null, revision), h("td", null, verdict)))
        : h("tr", null, h("td", { colSpan: 3 }, "Not verified — not an empty journal")))));
}

const base = Object.freeze({
  equity: unavailable,
  historical: unavailable,
  halt: "Unknown",
  reconciliation: "Not verified",
  journal: Object.freeze([])
});
const render = overrides => renderToStaticMarkup(h(EvidenceMock, { ...base, ...overrides }));

test("M01: verified synthetic zero is visible with a separate halt verdict", () => {
  const html = render({ equity: "USD 0.00", halt: "Confirmed durable halt" });
  assert.match(html, /Current equity<\/dt><dd>USD 0\.00<\/dd>/);
  assert.match(html, /Current halt<\/dt><dd>Confirmed durable halt<\/dd>/);
  assert.match(html, /Reconciliation<\/dt><dd>Not verified<\/dd>/);
});

test("M02: absent or unverified equity stays unavailable rather than zero", () => {
  const html = render({});
  assert.match(html, /Current equity<\/dt><dd>Unavailable — not verified<\/dd>/);
  assert.doesNotMatch(html, /USD 0\.00/);
  assert.match(html, /Not verified — not an empty journal/);
});

test("M03/M05: historical amount is not labeled as current after failed observation", () => {
  const html = render({ historical: "USD 98,000.01 — prior observation" });
  assert.match(html, /Current equity<\/dt><dd>Unavailable — not verified<\/dd>/);
  assert.match(html, /Last verified historical equity<\/dt><dd>USD 98,000\.01 — prior observation<\/dd>/);
  assert.match(html, /Current halt<\/dt><dd>Unknown<\/dd>/);
});

test("M06: unknown current halt is distinct from a prior confirmed halt", () => {
  const html = render({ halt: "Unknown — last historical halt confirmed" });
  assert.match(html, /Current halt<\/dt><dd>Unknown — last historical halt confirmed<\/dd>/);
  assert.doesNotMatch(html, /halt cleared|unhalted/i);
});

test("M09: intermediate permit and mismatched-policy final verdict remain distinct", () => {
  const html = render({ journal: [
    ["Reservation check", "Fixture revision A", "Permitted (intermediate only)"],
    ["Final admission", "Fixture revision B", "Not verified — policy mismatch"]
  ] });
  assert.match(html, /Reservation check<\/th><td>Fixture revision A<\/td><td>Permitted \(intermediate only\)<\/td>/);
  assert.match(html, /Final admission<\/th><td>Fixture revision B<\/td><td>Not verified — policy mismatch<\/td>/);
  assert.doesNotMatch(html, /Final admission<\/th><td>[^<]+<\/td><td>Permitted/);
});

test("fixture is explicitly synthetic, semantic and read-only; labels are escaped", () => {
  const html = render({ journal: [["<script>", "Fixture A", "Not verified"]] });
  assert.match(html, /Paper only — synthetic presentation fixture/);
  assert.match(html, /Not connected to an account. No execution authority./);
  assert.match(html, /<dl>/);
  assert.match(html, /<caption>Synthetic decision journal<\/caption>/);
  assert.match(html, /<th scope="col">Policy revision<\/th>/);
  assert.match(html, /<th scope="row">&lt;script&gt;<\/th>/);
  assert.doesNotMatch(html, /<script|<(?:button|input|form|select|a)(?:\s|>)/i);
});
