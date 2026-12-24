import { luhnValidate } from "@/lib/bankgiro/luhn";
import { looksLikeSwedishPersonalNumber } from "@/lib/customers/personal-number-shape";

/**
 * Copy of Accounted's src/lib/invariants/org-number.ts (platform, services/api api.common.invariants.org_number), the
 * functions the parties pages and forms call, copied by parties.web.01 and brought to f55bc8614 by platform.delta.07:
 * stripOrgNumberFormatting, isOrgNumberShaped, orgNumberKey, normalizeOrgNumber and formatOrgNumberDisplay, verbatim.
 * swedishNumberKind and isLegalPersonOrgNumber added by parties.delta.02 for PartyDossier and PartyFactsSection.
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

export type SwedishNumberKind = "legal_person" | "person" | "none";

/**
 * Whom a Swedish number belongs to, from the number alone (SFS 1974:174 2 §).
 *
 * A legal person's number has 20 or more where a birth date has its month, and
 * the century form of it starts with 16. A natural person's has a real month
 * and a plausible day ({@link looksLikeSwedishPersonalNumber}), with a 18, 19
 * or 20 century in the 12-digit form. Everything else is `none`: not a number
 * we can read, a 16 in front of a birth date, a birth century in front of a
 * company. No check digit: a mistyped personnummer is still a person's number,
 * so a door that needs a valid number asks {@link normalizeOrgNumber} as well.
 */
export function swedishNumberKind(
  raw: string | null | undefined,
): SwedishNumberKind {
  const key = orgNumberKey(raw);
  if (!raw || key === null) return "none";
  if (Number(key[2]) < 2)
    return looksLikeSwedishPersonalNumber(raw) ? "person" : "none";
  return /^(16)?\d{10}$/.test(stripOrgNumberFormatting(raw))
    ? "legal_person"
    : "none";
}

/** True when the number belongs to a legal person ({@link swedishNumberKind}). */
export function isLegalPersonOrgNumber(
  raw: string | null | undefined,
): boolean {
  return swedishNumberKind(raw) === "legal_person";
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

/**
 * Whether two written numbers are the same number: {@link partyOrgKey} on both
 * sides, so 556677-8899, 5566778899 and 165566778899 are one number and
 * BE0123456789 and FR0123456789 are two. A side with nothing on it is not the
 * same as anything.
 */
export function sameOrgNumber(
  a: string | null | undefined,
  b: string | null | undefined,
): boolean {
  const key = partyOrgKey(a);
  return key !== null && key === partyOrgKey(b);
}

/**
 * What decides that two register cards are one party: the 10-digit key for a
 * Swedish number, the letters and digits in upper case for any other, so a
 * foreign registration number keeps its country and two countries' numbers
 * with the same digits stay two parties. Mirrored by public.party_org_key,
 * which the provider migration and the card merge read.
 */
export function partyOrgKey(value: string | null | undefined): string | null {
  if (!value) return null;
  return (
    orgNumberKey(value) ??
    (value.replace(/[^0-9A-Za-z]/g, "").toUpperCase() || null)
  );
}
