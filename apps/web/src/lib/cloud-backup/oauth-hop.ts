/**
 * The browser half of the cloud backup's OAuth callbacks. Accounted's were same-origin routes that read the session
 * cookie. Google and Dropbox redirect to the web app's page of the same path, which calls the API route with the bearer
 * and `Accept: application/json` and goes where its `{redirect}` says: from the registered callback on the app's host to
 * /oauth/complete on the domain the person started from, and from there to the settings page (api.backup.routes).
 */
import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";

export interface BackupHopDeps {
  /** The signed-in session's token getter; null when signed out. */
  getAccessToken: (() => Promise<string | undefined>) | null;
  fetch?: typeof fetch;
  navigate?: (url: string) => void;
}

/**
 * One hop: `path` is the page's own, `search` its query string with the leading `?`, `failed` where a hop that got no
 * answer goes. Shared with the mail extension's callback (lib/mail/oauth-hop.ts).
 */
export async function followOAuthHop(
  path: string,
  search: string,
  deps: BackupHopDeps,
  failed: string,
): Promise<void> {
  // Replaced, so Back cannot run the spent code again.
  const navigate =
    deps.navigate ?? ((url: string) => window.location.replace(url));
  try {
    const res = await (deps.fetch ?? fetch)(apiUrl(`${path}${search}`), {
      headers: {
        Accept: "application/json",
        ...(await bearerHeaders(deps.getAccessToken)),
      },
      cache: "no-store",
    });
    if (!res.ok) throw new Error(`OAuth callback: ${res.status}`);
    const { redirect } = (await res.json()) as { redirect?: string };
    if (!redirect) throw new Error("OAuth callback without a redirect");
    navigate(redirect);
  } catch (error) {
    console.error("[oauth] callback hop failed", error);
    navigate(failed);
  }
}

export async function followBackupHop(
  path: string,
  search: string,
  deps: BackupHopDeps,
): Promise<void> {
  const provider = path.includes("/dropbox/")
    ? "dropbox"
    : (new URLSearchParams(search).get("provider") ?? "google_drive");
  await followOAuthHop(
    path,
    search,
    deps,
    `/settings/backup?${new URLSearchParams({ cloud_backup: "error", provider, reason: "exchange_failed" })}`,
  );
}
