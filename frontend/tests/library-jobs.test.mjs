import assert from "node:assert/strict";
import { test } from "node:test";
import { clampJobOffset, parseJobId } from "../src/lib/library-jobs.ts";

test("job links accept only positive integer IDs", () => {
  assert.equal(parseJobId("1"), 1);
  assert.equal(parseJobId("1200"), 1200);
  for (const value of ["", "0", "-1", "1.5", "abc", " 2", "2x"]) {
    assert.equal(parseJobId(value), 0, value);
  }
});

test("page offsets stay inside the result set", () => {
  assert.equal(clampJobOffset(0, 0, 50), 0);
  assert.equal(clampJobOffset(50, 1201, 50), 50);
  assert.equal(clampJobOffset(1200, 1201, 50), 1200);
  assert.equal(clampJobOffset(1250, 1201, 50), 1200);
  assert.equal(clampJobOffset(-10, 1201, 50), 0);
  assert.equal(clampJobOffset(50, 1201, 0), 50);
});
