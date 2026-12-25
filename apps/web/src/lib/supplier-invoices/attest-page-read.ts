import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * What an attest mail's link opens, or null when the link no longer opens anything (the API's 404: unknown, expired,
 * used, or an attester whose attest no longer counts). Any other failure throws: the link may still be good, so the
 * page's error boundary offers another try instead of calling it used.
 */
export async function readAttestPage<T>(path: string): Promise<T | null> {
  const res = await apiFetch(path, { cache: "no-store" });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`Attest page read failed: ${res.status}`);
  return ((await res.json()) as { data: T }).data;
}
