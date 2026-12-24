import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * What a public link page (/koppla/[token], /betala/[token]) opens on: the reads Accounted's server components made
 * through the service client. Null when the link opens nothing (malformed, unknown, expired or consumed: the token
 * routes' 404); any other refusal throws, as a failed server render did.
 */
export async function readLinkPage<T>(path: string): Promise<T | null> {
  const res = await apiFetch(path, { cache: "no-store" });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`link page read failed (${res.status})`);
  return ((await res.json()) as { data: T }).data;
}
