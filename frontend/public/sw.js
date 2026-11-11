/* tg-copy service worker.
 *
 * The console is useless offline by design - every number comes from the API.
 * What this worker buys is the shell: opening the installed app on a phone with
 * a dead network shows the last shell plus a clear message instead of the
 * browser's dinosaur, and a redeploy does not leave a stale hash behind.
 * Nothing under /api, /ws, /rss, /metrics or /healthz is ever cached: those
 * carry live state and a cached 200 would be a lie.
 */
const SHELL = "tgcopy-shell-v1";
/* Bumped per build by the sw-build-id plugin in vite.config.ts: the name is a
 * hash of the emitted asset list, so a redeploy opens a fresh cache and the
 * activate handler below deletes the previous one. With a fixed name every
 * release added its hashed chunks to the same cache and nothing ever evicted
 * them. */
const ASSETS = "tgcopy-assets-__BUILD_ID__";
const SKIP = ["/api/", "/ws/", "/rss/", "/metrics", "/healthz", "/docs", "/openapi.json"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(SHELL);
      // "/" is the whole SPA: every route renders from this one document.
      await cache.addAll([
        "/",
        "/theme-init.js",
        "/manifest.webmanifest",
        "/icon-192.png",
        "/icon-512.png",
        "/favicon.png",
      ]);
      await self.skipWaiting();
    })()
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      const names = await caches.keys();
      await Promise.all(
        names.filter((name) => name !== SHELL && name !== ASSETS).map((name) => caches.delete(name))
      );
      await self.clients.claim();
    })()
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (SKIP.some((prefix) => url.pathname.startsWith(prefix))) return;

  if (request.mode === "navigate") {
    event.respondWith(shellFirst(request));
  } else if (url.pathname.startsWith("/assets/")) {
    event.respondWith(cacheFirst(request));
  } else {
    event.respondWith(staleWhileRevalidate(request));
  }
});

/* Navigations go to the network first so a redeploy is picked up immediately;
 * the cached shell is only the fallback. Every successful navigation refreshes
 * the shell, so the offline copy is never older than the last page you opened. */
async function shellFirst(request) {
  try {
    const response = await fetch(request);
    if (response && response.ok) {
      const cache = await caches.open(SHELL);
      await cache.put("/", response.clone());
    }
    return response;
  } catch (error) {
    const cached = await caches.match("/");
    return cached || offline();
  }
}

async function cacheFirst(request) {
  const cache = await caches.open(ASSETS);
  const cached = await cache.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response && response.ok) await cache.put(request, response.clone());
  return response;
}

async function staleWhileRevalidate(request) {
  const cache = await caches.open(ASSETS);
  const cached = await cache.match(request);
  const network = fetch(request)
    .then((response) => {
      if (response && response.ok) cache.put(request, response.clone());
      return response;
    })
    .catch(() => null);
  return cached || (await network) || new Response("", { status: 504 });
}

function offline() {
  const html =
    "<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">" +
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">" +
    "<title>离线</title><body style=\"margin:0;min-height:100vh;display:grid;place-items:center;" +
    "background:#0E1621;color:#8A9BB0;font:14px/1.6 system-ui,-apple-system,sans-serif;text-align:center\">" +
    "<div><p style=\"color:#E6EDF5;font-size:15px;margin:0 0 6px\">连不上控制台</p>" +
    "<p style=\"margin:0 0 14px\">这个页面需要后端在线；网络恢复后刷新即可。</p>" +
    "<a href=\"/\" style=\"color:#2AABEE\">重试</a></div></body></html>";
  return new Response(html, { status: 503, headers: { "content-type": "text/html; charset=utf-8" } });
}
