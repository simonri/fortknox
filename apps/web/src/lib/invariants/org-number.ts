import { luhnValidate } from "@/lib/bankgiro/luhn";

/**
 * Copy of Accounted's src/lib/invariants/org-number.ts (platform, services/api api.common.invariants.org_number), the
 * functions the parties pages and forms call, copied by parties.web.01 and brought to f55bc8614 by platform.delta.07:
 * stripOrgNumberFormatting, isOrgNumberShaped, orgNumberKey, normalizeOrgNumber and formatOrgNumberDisplay, verbatim.
 * luhnValidate is the web copy in lib/bankgiro/luhn.ts (purchasing's file).
 */

/**
 * Strip the separators Swedish users and provider APIs put in org numbers:
 * hyphens, spaces, and the plus of YYMMDD+NNNN, the written form of a
 * personnummer whose holder has turned 100. A plus anywhere else stays, so a
 * phone number in the field is not read as a number.
 * Does not validate: use {@link isOrgNumberShaped} or {@link normalizeOrgNumber}.
 */
export function stripOrgNumberFormatting(raw: string): string {
  return raw.replace(/[\s-]/g, "").replace(/^(\d{6})\+(\d{4})$/, "$1$2");
}

/**
 * True when the input is structurally an org number: {@link orgNumberKey}
 * reads it, whatever its check digit.
 */
export function isOrgNumberShaped(raw: string | null | undefined): boolean {
  return orgNumberKey(raw) !== null;
}

/**
 * Lenient identity key for a Swedish org number: the 10 significant digits,
 * or null when the input is not org-number shaped.
 *
 * Strips separators (hyphens, spaces), keeps 10 digits as they are and takes
 * the last 10 of a 12-digit century-prefixed form: "16" for organisations,
 * "18"/"19"/"20" for the personnummer an enskild firma uses. Only those
 * prefixes: a 12-digit value that starts with anything else is a Swedish VAT
 * number typed into the wrong field (556012579001 = orgnr + "01"), and its
 * last 10 digits are somebody else's identity. No Luhn check on purpose.
 */
export function orgNumberKey(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const cleaned = stripOrgNumberFormatting(raw);
  if (/^\d{10}$/.test(cleaned)) return cleaned;
  if (/^(16|18|19|20)\d{10}$/.test(cleaned)) return cleaned.slice(2);
  return null;
}

/**
 * Normalize an org number to Accounted's canonical 10-digit storage form:
 * {@link orgNumberKey} plus the check digit, so it accepts exactly the written
 * forms the key reads and nothing a key would refuse.
 *
 * Returns null for any other length, non-digit content, a 12-digit value
 * without a 16, 18, 19 or 20 in front, or an invalid Luhn check digit. Storing
 * a structurally invalid org number would later be caught by Skatteverket SRU
 * and any receiving SIE4 system: refusing at the boundary keeps Accounted's
 * bookkeeping from accumulating under an unusable identifier.
 */
export function normalizeOrgNumber(
  raw: string | null | undefined,
): string | null {
  const key = orgNumberKey(raw);
  return key !== null && luhnValidate(key) ? key : null;
}

/**
 * Format an org number for display: `NNNNNN-NNNN`, whichever form it is stored
 * in. Returns the input unchanged when {@link orgNumberKey} cannot read it,
 * rather than print ten digits that are somebody else's number.
 */
export function formatOrgNumberDisplay(raw: string | null | undefined): string {
  if (!raw) return "";
  const key = orgNumberKey(raw);
  if (key === null) return raw;
  return `${key.substring(0, 6)}-${key.substring(6)}`;
}
