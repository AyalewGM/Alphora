// Static source contract for the disconnected monitor; not runtime guard evidence.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
const jsx = readFileSync(new URL("../src/main.jsx", import.meta.url), "utf8");
const monitor = jsx.slice(jsx.indexOf('<section className="panel portfolio-monitor"'), jsx.indexOf('<section className="panel risk-draft-panel"'));
test("the monitor distinguishes unknown new-buy guard from halt and reconciliation", () => {
  assert.ok(monitor.includes('<dt>New-buy reconciliation guard</dt><dd>UNKNOWN — not attested</dd>'));
  assert.ok(monitor.includes('<dt>Emergency halt</dt><dd>UNKNOWN — not attested</dd>'));
  assert.ok(monitor.includes('<dt>Independent loss monitoring</dt><dd>UNKNOWN — freshness not attested</dd>'));
  assert.ok(monitor.includes('<dt>Reconciliation</dt><dd>NOT VERIFIED</dd>'));
  assert.ok(monitor.includes('<dt>New buy admission authority</dt><dd>UNKNOWN — not attested</dd>'));
  assert.ok(monitor.includes('<dt>New sell admission authority</dt><dd>UNKNOWN — not attested</dd>'));
});
test("guard publication failure or clear status cannot imply durable containment or authorization", () => {
  assert.ok(monitor.includes('A reconciliation error does not prove a persistent new-buy block. A clear guard alone does not verify reconciliation or authorize orders.'));
  assert.ok(monitor.includes('New buy and sell admission authority must be verified separately from the local guard.'));
  assert.ok(monitor.includes('An accepted fill is not proof of completed settlement'));
  assert.ok(jsx.includes('Unattended paper execution BLOCKED — P0 #42'));
});

test("missing published halt does not attest independent loss observation freshness", () => {
  assert.ok(monitor.includes('No published halt does not prove loss monitoring is current or complete. A failed or stale loss observation leaves admission authority unverified.'));
});
