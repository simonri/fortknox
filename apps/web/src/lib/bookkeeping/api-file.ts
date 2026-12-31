/**
 * A file an API route serves, opened the way Accounted's plain links to `/api/...` opened it (bookkeeping.web.02).
 *
 * Accounted linked straight to the route (`<Link href="/api/.../arsredovisning/pdf" target="_blank">`, the NE-bilaga
 * SRU download): the browser sent the Supabase session cookie, and the route's Content-Disposition decided whether
 * the file opened in the tab (`inline`) or was saved under the server's filename (`attachment`). Fortknox's API is
 * another origin behind a bearer token, which a link cannot carry, so the click fetches the file through apiFetch and
 * hands the browser the same thing: `inline` opens the bytes in a new tab, `attachment` saves them under the filename
 * the route named. A failed response resolves `{ ok: false }` with the body, so the caller can show the error the
 * browser would have rendered as the route's JSON envelope.
 */
import { saveBlobToDisk } from "@/lib/browser/download-file";
import { apiFetch } from "@/lib/extensions/api-fetch";

export type ApiFileResult =
  | { ok: true; filename: string | null }
  | { ok: false; status: number; body: unknown };

/** The filename of a Content-Disposition header (`attachment; filename="NE_SRU_5560000000_2026.zip"`). */
export function contentDispositionFilename(
  header: string | null,
): string | null {
  if (!header) return null;
  const star = /filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)/.exec(header);
  if (star) {
    try {
      return decodeURIComponent(star[1].trim());
    } catch {
      // fall through to the plain parameter
    }
  }
  const plain = /filename\s*=\s*"([^"]*)"|filename\s*=\s*([^;]+)/.exec(header);
  if (!plain) return null;
  return (plain[1] ?? plain[2] ?? "").trim() || null;
}

/**
 * Fetch `path` (Accounted's route path minus `/api`) and open it as its Content-Disposition says. `newTab` is the
 * link's `target="_blank"`: the tab is then opened before the request, inside the click, so a popup blocker lets it
 * through, and closed again when the route fails or answers an attachment. A `#page=N` on the path opens an inline
 * PDF at that page.
 */
export async function openApiFile(
  path: string,
  { newTab = false }: { newTab?: boolean } = {},
): Promise<ApiFileResult> {
  const tab =
    newTab && typeof window !== "undefined" ? window.open("", "_blank") : null;
  try {
    const [route, fragment] = path.split("#", 2);
    const res = await apiFetch(route);
    if (!res.ok) {
      tab?.close();
      const body = await res.json().catch(() => null);
      return { ok: false, status: res.status, body };
    }
    const disposition = res.headers.get("Content-Disposition");
    const filename = contentDispositionFilename(disposition);
    const blob = await res.blob();
    if (disposition?.trim().toLowerCase().startsWith("attachment")) {
      tab?.close();
      saveBlobToDisk(blob, filename ?? "download");
      return { ok: true, filename };
    }
    const url = URL.createObjectURL(blob);
    const target = fragment ? `${url}#${fragment}` : url;
    if (tab) {
      tab.opener = null;
      tab.location.href = target;
    } else {
      // Accounted's link navigated this tab to the file; the SPA keeps its state and shows it beside.
      window.open(target, "_blank", "noopener,noreferrer");
    }
    // The tab has its own handle on the blob once it has loaded it; release ours after a while.
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
    return { ok: true, filename };
  } catch (err) {
    tab?.close();
    throw err;
  }
}
