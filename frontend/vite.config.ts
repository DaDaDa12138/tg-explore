import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

/* The service worker lives in public/, so Vite copies it verbatim and its cache
 * name would stay the same for every release: /assets/* is cache-first, so each
 * deploy would pile another set of hashed chunks into one ever-growing cache.
 * Stamping the name with a hash of the emitted asset list turns every deploy
 * into a new cache, and sw.js activate then drops the old one. */
function serviceWorkerBuildId(): Plugin {
  return {
    name: "sw-build-id",
    apply: "build",
    closeBundle() {
      const dist = fileURLToPath(new URL("./dist", import.meta.url));
      const worker = dist + "/sw.js";
      if (!existsSync(worker)) throw new Error("sw.js missing from dist: public/sw.js was not copied");
      const assets = readdirSync(dist + "/assets").sort().join("\n");
      const id = createHash("sha256").update(assets).digest("hex").slice(0, 10);
      const stamped = readFileSync(worker, "utf8").replaceAll("__BUILD_ID__", id);
      if (stamped.includes("__BUILD_ID__")) throw new Error("sw.js still carries __BUILD_ID__");
      writeFileSync(worker, stamped);
    },
  };
}

export default defineConfig({
  plugins: [react(), serviceWorkerBuildId()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8000", changeOrigin: true },
      "/ws": { target: "ws://127.0.0.1:8000", ws: true },
      "/healthz": { target: "http://127.0.0.1:8000", changeOrigin: true },
    },
  },
  build: {
    outDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: {
        // Pages are lazy-loaded, so without this React would land in whichever
        // page chunk loads first and be re-fetched on every navigation. Vendor
        // code only changes on upgrade, so it also stays cached across deploys.
        // Radix internals stay in one chunk (the shell needs dialog, dropdown and
        // tooltip on every page); tabs and switch are split out because only the
        // Routes and Accounts pages import them.
        manualChunks(id: string) {
          if (!id.includes("node_modules")) return;
          if (id.includes("node_modules/@radix-ui/")) {
            const name = id.split("node_modules/@radix-ui/")[1]?.split("/")[0] ?? "";
            if (name === "react-tabs" || name === "react-switch") return `vendor-radix-${name}`;
            return "vendor-radix";
          }
          if (id.includes("node_modules/@tanstack/")) return "vendor-query";
          // Icons are shared by every page, so without this Rollup emits one
          // ~400 byte chunk per icon (16 of them in the first split build).
          if (id.includes("node_modules/lucide-react/")) return "vendor-icons";
          if (/node_modules\/(react|react-dom|react-router|scheduler)\//.test(id)) {
            return "vendor-react";
          }
          return undefined;
        },
      },
    },
  },
});
