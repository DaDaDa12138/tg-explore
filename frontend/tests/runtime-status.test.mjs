import assert from "node:assert/strict";
import { test } from "node:test";
import { runtimeViewStatus } from "../src/lib/runtime-status.ts";

test("a failed refresh never keeps showing the previous fresh status", () => {
  assert.equal(runtimeViewStatus("fresh", true), "disconnected");
  assert.equal(runtimeViewStatus("stale", true), "disconnected");
});

test("a successful payload keeps its server status and missing payload is unavailable", () => {
  assert.equal(runtimeViewStatus("fresh", false), "fresh");
  assert.equal(runtimeViewStatus("stale", false), "stale");
  assert.equal(runtimeViewStatus(undefined, false), "unavailable");
});
