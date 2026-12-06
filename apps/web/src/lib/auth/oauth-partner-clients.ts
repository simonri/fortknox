/**
 * The browser part of Accounted's src/lib/auth/oauth-partner-clients.ts (auth.api.04's row): how a key minted
 * through a partner OAuth client is recognised by its api_keys.client value. Copied as a web lib by tenancy.delta.04
 * for lib/settings/mcp-connections.ts; the redirect matching and the service-role reads stay with auth's server port.
 */

/** api_keys.client of a key minted through a partner. */
export function partnerClientValue(slug: string): string {
  return `partner:${slug}`;
}

/** The slug behind an api_keys.client value, or null when it is not a partner's. */
export function partnerSlugOf(
  client: string | null | undefined,
): string | null {
  if (typeof client !== "string") return null;
  return /^partner:([a-z][a-z0-9_]{1,39})$/.exec(client)?.[1] ?? null;
}
