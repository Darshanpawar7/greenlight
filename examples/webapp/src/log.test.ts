import { test } from "node:test";
import assert from "node:assert/strict";
import { log } from "./log.ts";

test("log does not throw", () => {
  assert.doesNotThrow(() => log("hello"));
});
