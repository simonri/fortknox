/**
 * Inline TS idioms with no Accounted export, recorded as their own oracle.
 *
 * Accounted bans `Math.round(x * 100) / 100` (CLAUDE.md guard rail #9) yet older code still has it inline, so the
 * Python `api.money.js_round2` must reproduce it bit for bit. Each export here is that idiom, byte for byte as it
 * appears in Accounted, and nothing more.
 */

/** `Math.round(x * 100) / 100`, the two-decimal rounding idiom. */
export function mathRound2(x: number): number {
  return Math.round(x * 100) / 100;
}

/**
 * `JSON.stringify(JSON.parse(text))`: a request body as the TS re-serialized it (key order, number printing,
 * string escapes). Python: `js_stringify(json_parse(text))`. NaN/Infinity in `text` throw, as in `request.json()`.
 */
export function jsonReserialize(text: string): string {
  return JSON.stringify(JSON.parse(text));
}

/** `JSON.stringify(x)` of a number. Python: `js_number`. */
export function jsonNumber(x: number): string {
  return JSON.stringify(x);
}

/** `JSON.stringify(s)` of a string. Python: `js_string`. */
export function jsonString(s: string): string {
  return JSON.stringify(s);
}

/** `decodeURIComponent(s)`, throwing a URIError on a malformed escape. Python: `decode_uri_component`. */
export function decodeUriComponent(s: string): string {
  return decodeURIComponent(s);
}

/**
 * `new Intl.NumberFormat(locale, {style: 'decimal', minimumFractionDigits, maximumFractionDigits}).format(x)`: the
 * mail templates' customer amounts (invoice-templates.ts formatCurrencyForCustomer) and the reminder interest rate
 * (`toLocaleString('sv-SE', ...)`). Python: `api.common.format.intl_decimal`.
 */
export function intlDecimal(
  locale: string,
  min: number,
  max: number,
  x: number,
): string {
  return new Intl.NumberFormat(locale, {
    style: "decimal",
    minimumFractionDigits: min,
    maximumFractionDigits: max,
  }).format(x);
}

/** `url.domainToASCII(s)` (node:url). Python: `api.common.whatwg_url.domain_to_ascii`. */
export async function domainToAscii(s: string): Promise<string> {
  const { domainToASCII } = await import("node:url");
  return domainToASCII(s);
}

/** `Buffer.from(s, 'base64')` as hex. Python: `api.mailer.standard_webhook.node_base64_decode(s).hex()`. */
export function base64DecodeHex(s: string): string {
  return Buffer.from(s, "base64").toString("hex");
}
