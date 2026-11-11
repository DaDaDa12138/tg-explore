import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import { setUnauthorizedHandler } from "./api";
import { ErrorBoundary } from "./components/error-boundary";
import { ThemeProvider } from "./providers/theme-provider";
import { EventStreamProvider } from "./providers/event-stream";
import { Toaster } from "./components/ui/toast";
import type { AuthState } from "./types";
import "./index.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { refetchOnWindowFocus: false, retry: 1, staleTime: 5000 },
  },
});

// Any 401 outside the login endpoints means the session is gone: expired, or
// revoked because the operator logged out / changed 2FA somewhere else. Flip the
// shell back to the login screen and drop the per-page caches instead of leaving
// eleven pages polling into 401s behind a "cannot reach backend" card.
setUnauthorizedHandler(() => {
  queryClient.setQueryData<AuthState>(["auth-state"], (old) => ({
    needs_setup: old?.needs_setup ?? false,
    authenticated: false,
    public_api: old?.public_api ?? false,
    api_id: old?.api_id ?? 0,
    app_name: old?.app_name ?? "",
  }));
  queryClient.removeQueries({ predicate: (query) => query.queryKey[0] !== "auth-state" });
});

// A deploy replaces the hashed chunk files, so a tab left open across a deploy
// asks for names that no longer exist and the route silently fails to load.
// Vite emits this instead of leaving a blank page; reload once to pick up the
// new index.html, but not in a loop when the chunk is genuinely gone.
const RELOAD_KEY = "tgcopy.reloaded-at";
window.addEventListener("vite:preloadError", (event) => {
  const last = Number(window.sessionStorage.getItem(RELOAD_KEY) ?? 0);
  if (Date.now() - last < 30000) return;
  window.sessionStorage.setItem(RELOAD_KEY, String(Date.now()));
  event.preventDefault();
  window.location.reload();
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <ThemeProvider>
        <EventStreamProvider>
          <ErrorBoundary>
            <BrowserRouter>
              <App />
            </BrowserRouter>
            <Toaster />
          </ErrorBoundary>
        </EventStreamProvider>
      </ThemeProvider>
    </QueryClientProvider>
  </React.StrictMode>
);

// The shell is installable as a PWA (manifest + icons live in public/). The
// service worker only caches the shell and hashed assets, never /api or /rss.
// Registering in dev would cache Vite's module graph and fight HMR.
if (import.meta.env.PROD && "serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    void navigator.serviceWorker.register("/sw.js").catch(() => {
      /* private mode or a browser without support: the app still works */
    });
  });
}
