// Static source contract for the disconnected monitor; not runtime guard evidence.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
const jsx = readFileSync(new URL("../src/main.jsx", import.meta.url), "utf8");
const monitor = jsx.slice(jsx.indexOf('<section className="panel portfolio-monitor"'), jsx.indexOf('<section className="panel risk-draft-panel"'));
test("the monitor distinguishes unknown new-buy guard from halt and reconciliation", () => {
  assert.ok(monitor.includes('<dt>New-buy reconciliation guard</dt><dd>UNKNOWN — not attested</dd>'));
  assert.ok(monitor.includes('<dt>Emergency halt</dt><dd>UNKNOWN — not attested</dd>'));
  assert.ok(monitor.includes('<dt>Reconciliation</dt><dd>NOT VERIFIED</dd>'));
});
test("guard publication failure or clear status cannot imply durable containment or authorization", () => {
  assert.ok(monitor.includes('A reconciliation error does not prove a persistent new-buy block. A clear guard alone does not verify reconciliation or authorize orders.'));
  assert.ok(jsx.includes('Unattended paper execution BLOCKED — P0 #42'));
});
