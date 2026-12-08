import { luhnValidate } from "@/lib/bankgiro/luhn";

/**
 * Copy of Accounted's src/lib/invariants/org-number.ts (platform, services/api api.common.invariants.org_number), the
 * functions the parties pages and forms call, copied by parties.web.01: stripOrgNumberFormatting,
 * isOrgNumberShaped, normalizeOrgNumber and formatOrgNumberDisplay, verbatim. luhnValidate is the web copy in
 * lib/bankgiro/luhn.ts (purchasing's file).
 */

/**
 * Strip the separators Swedish users and provider APIs put in org numbers.
 * Does not validate: use {@link isOrgNumberShaped} or {@link normalizeOrgNumber}.
 */
export function stripOrgNumberFormatting(raw: string): string {
  return raw.replace(/[\s-]/g, "");
}

/**
 * True when the input is structurally an org number (10 or 12 digits after
 * separators are stripped), regardless of check digit.
 */
export function isOrgNumberShaped(raw: string | null | undefined): boolean {
  if (!raw) return false;
  const cleaned = stripOrgNumberFormatting(raw);
  return /^\d{10}$/.test(cleaned) || /^\d{12}$/.test(cleaned);
}

/**
 * Normalize an org number to Accounted's canonical 10-digit storage form.
 *
 * Accepts hyphen/space-formatted input in either of the two shapes Swedish
 * users commonly type:
 *  - 10 digits (5560125790 or 8001011231): stored as-is
 *  - 12 digits (198001011231): century prefix stripped
 *
 * Returns null for any other length, non-digit content, or invalid Luhn check
 * digit. Storing a structurally invalid org number would later be caught by
 * Skatteverket SRU and any receiving SIE4 system: refusing at the boundary
 * keeps Accounted's bookkeeping from accumulating under an unusable identifier.
 */
export function normalizeOrgNumber(
  raw: string | null | undefined,
): string | null {
  if (!raw) return null;
  const cleaned = stripOrgNumberFormatting(raw);
  let canonical: string;
  if (/^\d{10}$/.test(cleaned)) {
    canonical = cleaned;
  } else if (/^\d{12}$/.test(cleaned)) {
    canonical = cleaned.substring(2);
  } else {
    return null;
  }
  return luhnValidate(canonical) ? canonical : null;
}

/**
 * Format a canonical org number for display: `NNNNNN-NNNN`.
 * Returns the input unchanged when it is not org-number shaped.
 */
export function formatOrgNumberDisplay(raw: string | null | undefined): string {
  if (!raw) return "";
  const cleaned = stripOrgNumberFormatting(raw);
  const ten = /^\d{12}$/.test(cleaned) ? cleaned.substring(2) : cleaned;
  if (!/^\d{10}$/.test(ten)) return raw;
  return `${ten.substring(0, 6)}-${ten.substring(6)}`;
}

/**
 * Lenient identity key for a Swedish org number: the 10 significant digits,
 * or null when the input is not org-number shaped. Copied at f55bc8614 by
 * tenancy.web.08 with registrationNumberKey for addableEngagements
 * (lib/company-lookup/engagements.ts).
 *
 * Strips separators (hyphens, spaces), keeps 10 digits as they are and takes
 * the last 10 of a 12-digit century-prefixed form: "16" for organisations,
 * "18"/"19"/"20" for the personnummer an enskild firma uses. Only those
 * prefixes: a 12-digit value that starts with anything else is a Swedish VAT
 * number typed into the wrong field (556012579001 = orgnr + "01"), and its
 * last 10 digits are somebody else's identity. Letters are not stripped for
 * the same reason: BE0123456789 is a Belgian enterprise number, not the
 * Swedish 0123456789. Anything not shaped like a Swedish org number keys to
 * null and is stored and compared exactly as typed.
 */
export function orgNumberKey(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const cleaned = stripOrgNumberFormatting(raw);
  if (/^\d{10}$/.test(cleaned)) return cleaned;
  if (/^(16|18|19|20)\d{10}$/.test(cleaned)) return cleaned.slice(2);
  return null;
}

/** An enskild firma's registration number as TIC returns it: the century-prefixed personnummer and a 4-digit serial. */
const SOLE_TRADER_REGISTRATION = /^(18|19|20)\d{14}$/;

/**
 * {@link orgNumberKey} for a Bolagsverket registration number as TIC returns
 * it (CompanyRoles, Lens documents), or null when it is not one.
 *
 * TIC registers an enskild firma under 16 digits: the century-prefixed
 * personnummer plus a 4-digit serial (`2002010112360001` for personnummer
 * `0201011236`). Accounted stores that firm under the 10-digit personnummer,
 * so comparing the raw registration number with `companies.org_number` never
 * matches and a sole trader's own firm reads as a company not yet added.
 * Every other shape keys exactly as {@link orgNumberKey}.
 */
export function registrationNumberKey(
  raw: string | null | undefined,
): string | null {
  if (!raw) return null;
  const cleaned = stripOrgNumberFormatting(raw);
  if (SOLE_TRADER_REGISTRATION.test(cleaned)) return cleaned.slice(2, 12);
  return orgNumberKey(cleaned);
}
