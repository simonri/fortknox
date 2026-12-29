import {
  type BackupHopDeps,
  followOAuthHop,
} from "@/lib/cloud-backup/oauth-hop";

/**
 * The browser half of the Gmail consent's callback (api.mail.mail_extension): Google redirects to the web app's page of
 * the route's path, which asks the API route with the bearer and goes where its `{redirect}` says.
 */
export function followMailHop(
  path: string,
  search: string,
  deps: BackupHopDeps,
): Promise<void> {
  return followOAuthHop(path, search, deps, "/settings/mail?mail=failed");
}
