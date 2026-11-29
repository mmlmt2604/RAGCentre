import { currentScope } from "./scope";
import type { ApiError as ApiErrorBody, CsrfToken } from "./types";

const CSRF_HEADER = "X-RAGCentre-CSRF";
export const TEAM_HEADER = "X-RAGCentre-Team-ID";
const MUTATION_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

/**
 * The browser authenticates with the session cookie, never a bearer token (sessions for humans,
 * keys for automation). Same-origin fetch/XHR send the cookie by default; state-changing calls
 * also send the session's CSRF secret, fetched once and cached in memory.
 */
let memoryCsrf: string | null = null;
let csrfInFlight: Promise<string | null> | null = null;

export function setCsrf(token: string | null): void {
  memoryCsrf = token;
}

function fetchCsrf(): Promise<string | null> {
  if (!csrfInFlight) {
    csrfInFlight = fetch(new URL("/v1/auth/csrf", window.location.origin).toString(), { headers: { Accept: "application/json" } })
      .then(async (res) => (res.ok ? ((await res.json()) as CsrfToken).token : null))
      .catch(() => null)
      .finally(() => {
        csrfInFlight = null;
      });
  }
  return csrfInFlight;
}

async function csrfHeaders(method: string): Promise<Record<string, string>> {
  if (!MUTATION_METHODS.has(method)) return {};
  if (!memoryCsrf) memoryCsrf = await fetchCsrf();
  return memoryCsrf ? { [CSRF_HEADER]: memoryCsrf } : {};
}

/** An error returned by the API, or a network failure (status 0). */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown> | undefined;

  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }

  get isNetwork(): boolean {
    return this.status === 0;
  }
}

/** What went wrong with a request, for the app-level screens that react to it (a session that ended, an archived team). */
export interface ApiProblem {
  error: ApiError;
  path: string;
  /** The team the request named, if it named one. */
  team: string | null;
}
type Listener = (problem: ApiProblem) => void;
const problemListeners = new Set<Listener>();

/** Subscribe to failed answers (never to a request the scope has already abandoned). */
export function onApiProblem(listener: Listener): () => void {
  problemListeners.add(listener);
  return () => problemListeners.delete(listener);
}

function report(error: ApiError, path: string, team: string | null): void {
  problemListeners.forEach((listener) => listener({ error, path, team }));
}

/**
 * Sign-in, the session and setup links are about who you are, not about a team: they belong to no
 * scope and are never abandoned when one ends.
 */
export function isScoped(path: string): boolean {
  return !path.startsWith("/auth/") && path !== "/health" && path !== "/teams";
}

/** The routes that list or create a team's own things name the team in a header; everything else is found by its id. */
function namesTeam(path: string): boolean {
  return path === "/corpora" || path === "/providers" || path === "/keys";
}

function abandoned(): DOMException {
  return new DOMException("The team or user changed while this request was in flight.", "AbortError");
}

export interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  query?: Record<string, string | number | boolean | null | undefined>;
  signal?: AbortSignal;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? "GET";
  const url = new URL(`/v1${path}`, window.location.origin);
  for (const [key, value] of Object.entries(options.query ?? {})) {
    if (value !== undefined && value !== null && value !== "") url.searchParams.set(key, String(value));
  }

  // The scope is read once: this request is for that user and team, whatever happens before it answers.
  const scope = isScoped(path) ? currentScope() : null;
  const team = scope && namesTeam(path) ? scope.team : null;
  const headers: Record<string, string> = { Accept: "application/json", ...(await csrfHeaders(method)) };
  if (team) headers[TEAM_HEADER] = team;
  const stale = () => scope !== null && currentScope().generation !== scope.generation;
  if (stale()) throw abandoned();

  let body: BodyInit | undefined;
  if (options.body instanceof FormData) {
    body = options.body;
  } else if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }

  const signal = scope && options.signal ? AbortSignal.any([scope.signal, options.signal]) : (scope?.signal ?? options.signal);
  let response: Response;
  try {
    response = await fetch(url, { method, headers, body, signal });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, "network_error", "RAGCentre could not be reached. Check that the server is running.");
  }

  if (!response.ok) {
    const parsed = (await response.json().catch(() => null)) as ApiErrorBody | null;
    if (stale()) throw abandoned();
    const err = parsed?.error;
    const failure = new ApiError(
      response.status,
      err?.code ?? "http_error",
      err?.message ?? `The server answered ${response.status} ${response.statusText}.`,
      err?.details,
    );
    report(failure, path, team);
    throw failure;
  }

  if (response.status === 204) {
    if (stale()) throw abandoned();
    return undefined as T;
  }
  const parsed = (await response.json()) as T;
  if (stale()) throw abandoned();
  return parsed;
}

function errorFrom(status: number, statusText: string, text: string): ApiError {
  let parsed: ApiErrorBody | null = null;
  try {
    parsed = JSON.parse(text) as ApiErrorBody;
  } catch {
    /* not JSON */
  }
  const err = parsed?.error;
  return new ApiError(status, err?.code ?? "http_error", err?.message ?? `The server answered ${status} ${statusText}.`, err?.details);
}

/**
 * Multipart upload with progress (fetch cannot report upload progress). Resolves with the parsed
 * body and the status code, so callers can tell "created" (201) from "already there" (200).
 */
export async function upload<T>(
  path: string,
  form: FormData,
  options: { method?: "POST" | "PUT"; onProgress?: (fraction: number) => void; signal?: AbortSignal } = {},
): Promise<{ status: number; body: T }> {
  const csrf = await csrfHeaders(options.method ?? "POST");
  const scope = currentScope();
  const stale = () => currentScope().generation !== scope.generation;
  if (stale()) throw abandoned();
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(options.method ?? "POST", new URL(`/v1${path}`, window.location.origin).toString());
    for (const [k, v] of Object.entries({ Accept: "application/json", ...csrf })) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0) options.onProgress?.(e.loaded / e.total);
    };
    xhr.onload = () => {
      if (stale()) return reject(abandoned());
      if (xhr.status >= 200 && xhr.status < 300) {
        options.onProgress?.(1);
        resolve({ status: xhr.status, body: (xhr.responseText ? JSON.parse(xhr.responseText) : undefined) as T });
      } else {
        const failure = errorFrom(xhr.status, xhr.statusText, xhr.responseText);
        report(failure, path, null);
        reject(failure);
      }
    };
    xhr.onerror = () => reject(new ApiError(0, "network_error", "RAGCentre could not be reached. Check that the server is running."));
    xhr.onabort = () => reject(new DOMException("Upload cancelled", "AbortError"));
    options.signal?.addEventListener("abort", () => xhr.abort());
    scope.signal.addEventListener("abort", () => xhr.abort());
    xhr.send(form);
  });
}

/** Download a file the API serves (the session cookie authorises it; a plain link cannot). */
export async function download(path: string, filename: string): Promise<void> {
  const scope = currentScope();
  let response: Response;
  try {
    response = await fetch(new URL(`/v1${path}`, window.location.origin).toString(), { signal: scope.signal });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, "network_error", "RAGCentre could not be reached. Check that the server is running.");
  }
  if (!response.ok) {
    const failure = errorFrom(response.status, response.statusText, await response.text());
    report(failure, path, null);
    throw failure;
  }
  const url = URL.createObjectURL(await response.blob());
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
