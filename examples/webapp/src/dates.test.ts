import { describe, test } from "node:test";
import assert from "node:assert/strict";
import { daysLeft, formatDue } from "./dates.ts";

describe("formatDue", () => {
  test("formats a UTC deadline as a local date", () => {
    assert.equal(formatDue(new Date("2026-11-30T18:00:00Z")), "2026-11-30");
  });
  test("keeps the date of a midnight deadline", () => {
    assert.equal(formatDue(new Date("2026-12-01T00:00:00Z")), "2026-12-01");
  });
});

describe("daysLeft", () => {
  test("counts started days", () => {
    assert.equal(daysLeft(new Date("2026-11-30T18:00:00Z"), new Date("2026-11-28T12:00:00Z")), 3);
  });
});
