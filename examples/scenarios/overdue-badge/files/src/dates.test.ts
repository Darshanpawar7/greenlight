import { describe, test } from "node:test";
import assert from "node:assert/strict";
import { daysLeft, formatDue, isOverdue } from "./dates.ts";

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

describe("isOverdue", () => {
  test("is true only after the deadline", () => {
    const due = new Date("2026-11-30T18:00:00Z");
    assert.equal(isOverdue(due, new Date("2026-11-30T17:59:00Z")), false);
    assert.equal(isOverdue(due, new Date("2026-11-30T18:01:00Z")), true);
  });
});
