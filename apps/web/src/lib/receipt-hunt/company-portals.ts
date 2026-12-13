/**
 * Owner-module value of Accounted's src/lib/receipt-hunt/company-portals.ts (purchasing, purchasing.api.08): the link
 * rule normalizePortalUrl with its constants, copied verbatim as a typed stub value (RULINGS 1). The Inkorg's
 * PortalLinkForm (documents.web.02) runs it as the person types, before anything is sent. Pinned by
 * company-portals.test.ts beside it (the TS's normalizePortalUrl cases); its row in
 * docs/port/manifest/stubs/documents.csv is closed by purchasing, which replaces this file with the port.
 */

export const MAX_PORTAL_URL_LENGTH = 2048;

export type PortalUrlResult = { ok: true; url: string } | { ok: false };

/** A scheme at the start of what was pasted: "https:", "javascript:", "data:". */
const SCHEME = /^([a-z][a-z0-9+.-]*):/i;
/** "minasidor.telia.se:8443/..." is a host and a port, not a scheme. */
const HOST_AND_PORT = /^[^/?#@:\s]+\.[^/?#@:\s]+:\d+(?:[/?#]|$)/;
/** A host of dot-separated labels: "minasidor.telia.se", never "localhost" or "telia.". */
const DOTTED_HOST = /^[^.]+(?:\.[^.]+)+$/;

/**
 * The link to store, from what a person pasted, or a refusal:
 *   - https only. A link without a scheme gets https:// in front, an http://
 *     link is moved to https://, and any other scheme (javascript:, data:,
 *     mailto:) is refused;
 *   - no user name or password in it (user:pass@);
 *   - a host with a dot, and no whitespace anywhere;
 *   - the query string is dropped, since that is where one-time tokens and
 *     sessions ride; the path and the fragment stay (a portal routed on
 *     "#/billing" needs it);
 *   - at most 2048 characters.
 * A bare host keeps no trailing slash, the way the directory writes them.
 */
export function normalizePortalUrl(
  input: string | null | undefined,
): PortalUrlResult {
  let text = (input ?? "").trim();
  if (!text || text.length > MAX_PORTAL_URL_LENGTH * 2 || /\s/.test(text))
    return { ok: false };

  if (text.startsWith("//")) text = `https:${text}`;
  else {
    const scheme = SCHEME.exec(text);
    if (!scheme || HOST_AND_PORT.test(text)) text = `https://${text}`;
    else if (scheme[1].toLowerCase() === "http")
      text = `https:${text.slice(scheme[0].length)}`;
    else if (scheme[1].toLowerCase() !== "https") return { ok: false };
  }

  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return { ok: false };
  }
  if (url.protocol !== "https:" || url.username || url.password)
    return { ok: false };
  if (!DOTTED_HOST.test(url.hostname)) return { ok: false };

  url.search = "";
  let out = url.toString();
  if (url.pathname === "/" && !url.hash) out = out.replace(/\/$/, "");
  if (out.length > MAX_PORTAL_URL_LENGTH) return { ok: false };
  return { ok: true, url: out };
}
