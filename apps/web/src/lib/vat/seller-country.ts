/**
 * Stub of Accounted's src/lib/vat/seller-country.ts (vat.api.03): swedishVatNumberAbroad and the private helpers it
 * reads (vatNumberCountry, namedCountries and its patterns, countryEndingAddress, withoutTrailingContact,
 * withoutPostcode, countryOfLastPart), with their TS bodies, for lib/expenses/expense-claim-vat.ts. vat takes the
 * file over, with sellerCountry, countryFromAddress and looksForeign, when its web side lands.
 */

import { isMalformedEuVatNumber } from "@/lib/invariants/vat-number";
import {
  COUNTRY_OPTIONS,
  countryCodeOfPrintedName,
  vatNumberCountryPrefix,
} from "./country-codes";

// Added by documents.web.01 for the Inkorg's focus view (its seller-country chips, the one-click plan's types).
export type SellerRegion = "se" | "eu" | "non_eu";

export type SupplierTypeForRegion =
  | "swedish_business"
  | "eu_business"
  | "non_eu_business";

/** What the reading says about the seller, as far as the country goes (the extraction's supplier block fits). */
export interface SellerIdentity {
  vatNumber?: string | null;
  iban?: string | null;
  orgNumber?: string | null;
  address?: string | null;
}

const SWEDEN = "SE";

/**
 * The country a VAT number's prefix names. A prefix with no digits after it is
 * no VAT number, and neither is an EU prefix whose national part is not that
 * state's number: "SESL000D", a US seller's VAT-code label, read as Sweden and
 * sent a reverse-charge purchase to Swedish input VAT (crm#1411). The next
 * source in the order decides then.
 */
function vatNumberCountry(vatNumber: string | null | undefined): string | null {
  const prefix = vatNumberCountryPrefix(vatNumber);
  if (
    !prefix ||
    !/\d/.test(vatNumber ?? "") ||
    isMalformedEuVatNumber(vatNumber)
  )
    return null;
  if (prefix === "EL") return "GR";
  if (prefix === "XI") return "GB";
  return prefix;
}

/**
 * Country names as an address prints them: every name the pickers know, in
 * Swedish and English, and the spellings addresses use beside them.
 */
const COUNTRY_NAMES: ReadonlyArray<readonly [string, string]> = [
  // "Island" (Iceland in Swedish) is an English word in addresses (Rhode Island, Long Island).
  ...COUNTRY_OPTIONS.flatMap((c) => [
    [c.nameEn, c.code] as const,
    [c.name, c.code] as const,
  ]).filter(([name]) => name !== "Island"),
  ["Northern Ireland", "GB"],
  ["Nordirland", "GB"],
  ["United States of America", "US"],
  ["U.S.A.", "US"],
  ["Förenta staterna", "US"],
  ["Great Britain", "GB"],
  ["England", "GB"],
  ["Scotland", "GB"],
  ["Skottland", "GB"],
  ["Wales", "GB"],
  ["Deutschland", "DE"],
  ["Czechia", "CZ"],
  ["Holland", "NL"],
];

const US_STATE_NAMES = [
  "Alabama",
  "Alaska",
  "Arizona",
  "Arkansas",
  "California",
  "Colorado",
  "Connecticut",
  "Delaware",
  "Florida",
  "Georgia",
  "Hawaii",
  "Idaho",
  "Illinois",
  "Indiana",
  "Iowa",
  "Kansas",
  "Kentucky",
  "Louisiana",
  "Maine",
  "Maryland",
  "Massachusetts",
  "Michigan",
  "Minnesota",
  "Mississippi",
  "Missouri",
  "Montana",
  "Nebraska",
  "Nevada",
  "New Hampshire",
  "New Jersey",
  "New Mexico",
  "New York",
  "North Carolina",
  "North Dakota",
  "Ohio",
  "Oklahoma",
  "Oregon",
  "Pennsylvania",
  "Rhode Island",
  "South Carolina",
  "South Dakota",
  "Tennessee",
  "Texas",
  "Utah",
  "Vermont",
  "Virginia",
  "Washington",
  "West Virginia",
  "Wisconsin",
  "Wyoming",
];

const US_STATE_CODES =
  "AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY";

/** What may follow a US ZIP: the end, a comma or line break, or the country's name. */
const AFTER_ZIP = "(?=\\s*(?:$|[,\\n]|USA\\b|U\\.S\\.A\\.|United States))";

/**
 * A state's two letters after the city's comma and before a five-digit ZIP
 * (optionally ZIP+4) that ends the line: "San Francisco, CA 94107". The ZIP
 * ending it keeps a European postcode with its country prefix ("DE 10117
 * Berlin") from reading as one.
 */
const US_STATE_ZIP = new RegExp(
  `,\\s*(?:${US_STATE_CODES})\\.?\\s+\\d{5}(?:-\\d{4})?${AFTER_ZIP}`,
  "g",
);

/** A state named in full before a ZIP code: "Austin, Texas 78701". */
const US_STATE_NAME_ZIP = new RegExp(
  `\\b(?:${US_STATE_NAMES.join("|")})\\s*,?\\s+\\d{5}(?:-\\d{4})?${AFTER_ZIP}`,
  "gi",
);

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Letters on both sides decide a word: å, ä, ö and é count as letters. */
const NAME_PATTERNS: ReadonlyArray<{ re: RegExp; code: string }> =
  COUNTRY_NAMES.map(([name, code]) => ({
    re: new RegExp(`(?<![\\p{L}])${escapeRegExp(name)}(?![\\p{L}])`, "giu"),
    code,
  }));

interface NamedCountry {
  at: number;
  end: number;
  code: string;
}

/** Every country the address names on its own, where it stands. */
function namedCountries(address: string | null | undefined): NamedCountry[] {
  const text = address?.trim();
  if (!text) return [];
  const found: NamedCountry[] = [];
  for (const { re, code } of NAME_PATTERNS) {
    for (const match of text.matchAll(re)) {
      const at = match.index ?? 0;
      found.push({ at, end: at + match[0].length, code });
    }
  }
  // A US state before its ZIP counts like the country's name, where it stands (1 Ireland Ave, Boston, MA 02110).
  for (const re of [US_STATE_ZIP, US_STATE_NAME_ZIP]) {
    for (const match of text.matchAll(re)) {
      const at = match.index ?? 0;
      found.push({ at, end: at + match[0].length, code: "US" });
    }
  }
  return found.filter(
    (one) =>
      !found.some(
        (other) =>
          other !== one &&
          other.at <= one.at &&
          other.end >= one.end &&
          other.end - other.at > one.end - one.at,
      ),
  );
}

/**
 * The country the address names when the VAT number is Swedish and the
 * address is abroad, else null. A business established abroad can register
 * for VAT in Sweden, so its number starts with SE; whether it is established
 * here for the sale (ML 2023:200 16 kap. 4 §) decides whether it owes the
 * VAT or the buyer does (16 kap. 9 §), and the document does not tell. The
 * caller asks the person; nothing decides it as Swedish or as foreign.
 */
export function swedishVatNumberAbroad(
  identity: SellerIdentity | null | undefined,
): string | null {
  if (vatNumberCountry(identity?.vatNumber) !== SWEDEN) return null;
  return countryEndingAddress(identity?.address);
}

/**
 * What may follow an address's country, then the end: digits and
 * punctuation ("10117", "95014-2083"), or one postcode of up to ten letters,
 * digits, spaces or hyphens with a digit among them ("SW1A 1AA", "D02 X285").
 * Prose after the name ("Danmark 1, 755 91 Uppsala", "Israel Andersson, ...")
 * is no postcode.
 */
const AFTER_COUNTRY =
  /^(?:[\s\d.,-]*|[\s.,-]*(?=[A-Za-z0-9 -]*\d)[A-Za-z0-9][A-Za-z0-9 -]{0,9}[\s.,]*)$/;

/** A phone number with its label, to the end of its part: "Tel +65 6123 4567", "Ph. (555) 123". */
const LABELLED_PHONE =
  /\b(?:tel|tfn|telefon|phone|ph|fax|mob|mobile)\b\.?\s*:?\s*[+(\d][^,\n]*/gi;

/**
 * A part of an address that is no place: digits alone (a postcode, a phone
 * number), an e-mail, a web address, or a labelled e-mail, web address or
 * registration number ("VAT: SE...", "Org.nr 556...").
 */
const NOT_A_PLACE =
  /^(?:[^\p{L}]*|.*@.*|(?:www\.|https?:\/\/).*|(?:e-?mail|e-?post|web(?:site)?|webb|vat|tax|gst|org|reg|momsreg)\b.*[\d.].*)$/iu;

/** The address without what may follow its country: labelled phone numbers, and last parts (by comma or line) that are no place. */
function withoutTrailingContact(text: string): string {
  const parts = text.replace(LABELLED_PHONE, "").split(/[,\n]/);
  while (parts.length > 0 && NOT_A_PLACE.test(parts[parts.length - 1]!.trim()))
    parts.pop();
  return parts.join(",").trim();
}

/** A name without the postcode words before or after it: "Malaysia" of "50000 Malaysia". */
function withoutPostcode(text: string): string {
  const words = text.trim().split(/\s+/);
  // Any script's digits: a postcode in Arabic-Indic digits beside "مصر" is one too.
  while (words.length > 0 && /\p{Nd}/u.test(words[0]!)) words.shift();
  while (words.length > 0 && /\p{Nd}/u.test(words[words.length - 1]!))
    words.pop();
  return words.join(" ");
}

/**
 * The country an address's last part (by comma or line) names, or null. A
 * code counts only as the whole part ("..., DE", "..., U.K."): two letters
 * left beside a number are a floor, a giro or a box ("4 tr", "BG 5050-1055").
 * A name of three letters or more counts with a postcode beside it, or as
 * one side of a slash, a dash or brackets ("Schweiz/Suisse", "Norway (NO)").
 */
function countryOfLastPart(text: string): string | null {
  const part = (text.split(/[,\n]/).pop() ?? "").trim();
  if (/^[A-Za-z]{2}$/.test(part) || /^(?:[A-Za-z]\.){2,3}$/.test(part))
    return countryCodeOfPrintedName(part.replace(/\./g, ""));
  for (const piece of [part, ...part.split(/\s*[/()]\s*|\s+-\s+/)]) {
    const name = withoutPostcode(piece);
    if (name.replace(/[^\p{L}]/gu, "").length < 3) continue;
    const code = countryCodeOfPrintedName(name);
    if (code) return code;
  }
  return null;
}

/**
 * The country other than Sweden that ends an address, or null. The name must
 * close the address (a postcode, a phone number, an e-mail or a web address
 * may follow), so a person or a street called after a country inside a
 * Swedish address ("c/o Israel Andersson", "Danmark 1, 755 91 Uppsala") is no
 * country; an address that names Sweden anywhere is Swedish; and a last part
 * that is a country's code or any name a document prints for it counts
 * (country-codes.ts countryCodeOfPrintedName), as a Peppol delivery writes it
 * ("Hauptstr. 1, 10117 Berlin, DE") or a seller its own ("..., UK",
 * "..., Nederland", "..., Malaysia"). A wrong country here only makes the
 * caller ask; a missed one lets Swedish VAT be deducted.
 */
function countryEndingAddress(
  address: string | null | undefined,
): string | null {
  const text = withoutTrailingContact(address?.trim() ?? "");
  if (!text) return null;
  const named = namedCountries(text);
  if (named.some((one) => one.code === SWEDEN)) return null;
  if (named.length > 0) {
    const last = named.reduce((latest, one) =>
      one.at > latest.at ? one : latest,
    );
    if (AFTER_COUNTRY.test(text.slice(last.end))) return last.code;
  }
  const printed = countryOfLastPart(text);
  return printed && printed !== SWEDEN ? printed : null;
}
