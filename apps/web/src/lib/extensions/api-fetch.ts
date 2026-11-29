/**
 * The raw `Response` of an API route, for the extension helpers ported from Accounted's
 * `fetch('/api/...')` calls that read the status and body themselves (mail-connections.ts,
 * use-receipt-hunt.ts, arcim-document-import-flow.ts).
 *
 * Fortknox: Accounted fetched its own origin with the Supabase session cookie. The API is another
 * origin here and authenticates with the Auth0 bearer token, so the request goes through the
 * generated client (its base URL and the auth provider's request interceptor) and this hands back
 * the response the network gave, unread. `path` is Accounted's path without `/api`. A network
 * failure rejects, as `fetch` did.
 */
import { client } from "@/lib/client";

export interface ApiFetchInit {
  method?: "GET" | "POST" | "PATCH" | "PUT" | "DELETE";
  cache?: RequestCache;
  headers?: HeadersInit;
  /** Sent as given (already serialised), as `fetch` sends a string body. A FormData body goes out as multipart with
   *  the boundary the browser picks, as `fetch` sends it (the client's default JSON Content-Type is dropped). */
  body?: string | FormData;
  /** Aborts the request, as `fetch`'s signal does. */
  signal?: AbortSignal;
  /** Lets the request outlive the page, as `fetch`'s keepalive does (an editor's unmount cleanup). */
  keepalive?: boolean;
}

export async function apiFetch(
  path: string,
  init: ApiFetchInit = {},
): Promise<Response> {
  let raw: Response | undefined;
  const multipart = init.body instanceof FormData;
  const result = await client.request({
    method: init.method ?? "GET",
    url: path,
    cache: init.cache,
    headers: multipart
      ? { ...headerRecord(init.headers), "Content-Type": null }
      : init.headers,
    signal: init.signal,
    keepalive: init.keepalive,
    body: init.body,
    bodySerializer: null,
    // The client reads a failed response's body; it reads this copy so `raw` stays unread.
    parseAs: "stream",
    fetch: (async (request: Request) => {
      raw = await globalThis.fetch(request);
      return raw.clone();
    }) as typeof fetch,
  });
  if (!raw) throw result.error;
  return raw;
}

function headerRecord(
  headers: HeadersInit | undefined,
): Record<string, string> {
  return Object.fromEntries(new Headers(headers).entries());
}

/** The call shape of an injectable fetcher: Accounted typed it `typeof fetch`, whose DOM type here also demands
 *  `fetch.preconnect`, which no test double or wrapper has. */
export type Fetcher = (
  input: RequestInfo | URL,
  init?: RequestInit,
) => Promise<Response>;

/**
 * `apiFetch` in `fetch`'s shape, for helpers that take an injectable fetcher (Accounted's default was the global
 * `fetch` on a relative `/api/...` path).
 */
export const apiFetcher: Fetcher = (input, init) =>
  apiFetch(String(input), {
    method: init?.method as ApiFetchInit["method"],
    cache: init?.cache,
    headers: init?.headers,
    body: init?.body as string | undefined,
    signal: init?.signal ?? undefined,
  });
