import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";

const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

// Structural regression for the implicit grid track's automatic minimum.
// A 640px table must overflow its own scroll region, not the entire page.
// This is not a substitute for rendered narrow-viewport browser tests.
test("risk draft panel allows its grid track to shrink below preview table width", () => {
  const rules = [...css.matchAll(/\.risk-draft-panel\s*\{([^}]+)\}/g)];
  assert.equal(rules.length, 1);
  assert.match(rules[0][1], /(?:^|;)\s*display\s*:\s*grid\s*(?:;|$)/);
  assert.match(rules[0][1], /(?:^|;)\s*grid-template-columns\s*:\s*minmax\(\s*0\s*,\s*1fr\s*\)\s*(?:;|$)/);
});

test("risk preview table retains its own horizontal scroll region", () => {
  const wrap = css.match(/\.draft-review-wrap\s*\{([^}]+)\}/);
  const table = css.match(/\.draft-review-table\s*\{([^}]+)\}/);
  assert.ok(wrap && table);
  assert.match(wrap[1], /(?:^|;)\s*overflow-x\s*:\s*auto\s*(?:;|$)/);
  assert.match(wrap[1], /(?:^|;)\s*max-width\s*:\s*100%\s*(?:;|$)/);
  assert.match(table[1], /(?:^|;)\s*min-width\s*:\s*640px\s*(?:;|$)/);
});
