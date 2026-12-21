export type Json = Record<string, unknown>;

export class ApiError extends Error {
  status: number;
  detail: unknown;
  constructor(status: number, detail: unknown) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
  }
}

/**
 * Endpoints whose 401 is a normal answer rather than a dead session: the login
 * form replies 401 for a wrong password, and /api/auth/state is how the shell
 * asks "am I logged in?" in the first place. Anything else answering 401 means
 * the session is gone (expired, revoked, or the admin row was deleted).
 */
const AUTH_PATHS = new Set(["/api/auth/login", "/api/auth/state"]);

type UnauthorizedHandler = () => void;

let onUnauthorized: UnauthorizedHandler | null = null;

/**
 * Register the shell's reaction to a dead session. Without this every page keeps
 * polling into 401s and the only way back to the login screen is a manual
 * reload, which reads as "the backend is down" even though it is answering.
 */
export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  onUnauthorized = handler;
}

function csrfToken(): string {
  const match = document.cookie.match(/(?:^|;\s*)tgc_csrf=([^;]+)/);
  return match ? decodeURIComponent(match[1]) : "";
}

export type Options = Omit<RequestInit, "body" | "signal"> & {
  json?: unknown;
  query?: Record<string, string | number | boolean | undefined | null>;
  signal?: AbortSignal;
  /** 0 disables the deadline; defaults to 30 seconds. */
  timeoutMs?: number;
};

const DEFAULT_TIMEOUT_MS = 30_000;

export interface RawApiResult<T = unknown> {
  data: T;
  text: string;
  bytes: Uint8Array;
  response: Response;
}

async function performRequest(
  path: string,
  options: Options = {},
): Promise<{ response: Response; text: string; bytes: Uint8Array }> {
  const { json, query, headers, signal, timeoutMs = DEFAULT_TIMEOUT_MS, ...rest } = options;
  let url = path;
  if (query) {
    const params = new URLSearchParams();
    Object.entries(query).forEach(([key, value]) => {
      if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
    });
    const qs = params.toString();
    if (qs) url += (url.includes("?") ? "&" : "?") + qs;
  }

  // React Query cancels a query by aborting its signal. Forward that signal into
  // our own controller so the timeout and the caller share one fetch lifetime.
  const controller = new AbortController();
  const forwardAbort = () => {
    controller.abort(signal?.reason ?? new DOMException("Aborted", "AbortError"));
  };
  if (signal) {
    if (signal.aborted) forwardAbort();
    else signal.addEventListener("abort", forwardAbort, { once: true });
  }
  const timer =
    timeoutMs > 0
      ? setTimeout(() => controller.abort(new DOMException("请求超时", "TimeoutError")), timeoutMs)
      : undefined;

  const init: RequestInit = {
    credentials: "same-origin",
    ...rest,
    headers: { ...(headers ?? {}) },
    signal: controller.signal,
  };
  if (json !== undefined) {
    init.method = init.method ?? "POST";
    init.body = JSON.stringify(json);
    (init.headers as Record<string, string>)["content-type"] = "application/json";
  }
  const method = (init.method ?? "GET").toUpperCase();
  if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
    (init.headers as Record<string, string>)["x-csrf-token"] = csrfToken();
  }

  try {
    const response = await fetch(url, init);
    const bytes = new Uint8Array(await response.arrayBuffer());
    const text = new TextDecoder("utf-8").decode(bytes);
    if (!response.ok) {
      const data = text ? safeParse(text) : null;
      if (response.status === 401 && !AUTH_PATHS.has(path.split("?")[0])) onUnauthorized?.();
      const detail = (data as Json | null)?.detail ?? data ?? response.statusText;
      throw new ApiError(response.status, detail);
    }
    return { response, text, bytes };
  } catch (error) {
    if (controller.signal.reason instanceof DOMException && controller.signal.reason.name === "TimeoutError") {
      throw new ApiError(0, "请求超时，请检查网络后重试");
    }
    throw error;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    signal?.removeEventListener("abort", forwardAbort);
  }
}

/**
 * Fetch a JSON endpoint while also returning the exact UTF-8 bytes received.
 * Used for snapshot exports: never stringify a parsed object when the response
 * itself must be preserved (64-bit integers can lose precision when parsed).
 */
export async function apiRaw<T = unknown>(path: string, options: Options = {}): Promise<RawApiResult<T>> {
  const { response, text, bytes } = await performRequest(path, options);
  const data = text ? safeParse(text) : null;
  return { data: data as T, text, bytes, response };
}

export async function api<T = unknown>(path: string, options: Options = {}): Promise<T> {
  const { data } = await apiRaw<T>(path, options);
  return data;
}

function safeParse(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const detail = error.detail;
    if (typeof detail === "string") return detail;
    if (detail && typeof detail === "object") {
      const record = detail as Json;
      if (typeof record.message === "string") return record.message;
      if (typeof record.detail === "string") return record.detail;
    }
    return error.message;
  }
  if (error instanceof Error) return error.message;
  return String(error);
}
