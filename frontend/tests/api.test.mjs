import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { ApiError, api } from "../src/api.ts";

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

function hangingFetch() {
  globalThis.fetch = (_url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(init.signal.reason), { once: true });
    });
}

test("a request past its deadline becomes a readable ApiError", async () => {
  hangingFetch();

  await assert.rejects(api("/api/slow", { timeoutMs: 10 }), (error) => {
    assert.ok(error instanceof ApiError);
    assert.equal(error.status, 0);
    assert.equal(error.detail, "请求超时，请检查网络后重试");
    return true;
  });
});

test("a caller abort stays an AbortError instead of looking like a failure", async () => {
  hangingFetch();
  const controller = new AbortController();

  const request = api("/api/slow", { signal: controller.signal, timeoutMs: 0 });
  controller.abort();

  await assert.rejects(request, (error) => {
    assert.equal(error.name, "AbortError");
    return true;
  });
});
