import { test } from "node:test";
import assert from "node:assert/strict";
import { parseDeadline } from "./parse.ts";

test("parses a plain date as UTC midnight", () => {
  assert.equal(parseDeadline("2026-11-30").toISOString(), "2026-11-30T00:00:00.000Z");
});
test("parses a full timestamp", () => {
  assert.equal(parseDeadline(" 2026-11-30T18:00:00Z ").toISOString(), "2026-11-30T18:00:00.000Z");
});
test("rejects nonsense", () => {
  assert.throws(() => parseDeadline("soon"));
});
