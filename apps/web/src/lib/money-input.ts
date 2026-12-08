import { roundOre } from "@/lib/money";

/**
 * Stub of parseAmountInput, formatAmountInput and multiplyOre from Accounted's src/lib/money.ts (platform.api.06,
 * whose port is apps/web/src/lib/money.ts at the previous pin), with their TS bodies and the private helpers they
 * read (parseDecimalInput's grammar, decimalDigits and pow10). platform brings money.ts to the pin, exports these
 * from it and deletes this file.
 */

/** A finite number's shortest round-trip decimal as an integer and its count of decimals: 1.005 → [1005n, 3]. */
function decimalDigits(n: number): [bigint, number] {
  const [mantissa, e] = String(Math.abs(n)).split("e");
  const [whole, fraction = ""] = mantissa.split(".");
  const scale = fraction.length - (e ? Number(e) : 0);
  return scale < 0
    ? [BigInt(whole + fraction) * pow10(-scale), 0]
    : [BigInt(whole + fraction), scale];
}

/** 10 to the power of a non-negative integer, as a bigint (no bigint literals: the build targets ES2017). */
function pow10(exponent: number): bigint {
  return BigInt(`1${"0".repeat(exponent)}`);
}

/**
 * `a × b` rounded to the öre, half away from zero, computed on the decimals
 * the two numbers are written with rather than on their binary floats: what
 * PostgreSQL's `round(a * b, 2)` on numeric answers. A foreign invoice's SEK
 * total (total × exchange rate) is judged by both the attest rules here and
 * in SQL, and the float product can land on the wrong side of a half öre
 * (33.33 × 11.5 is 383.29499… as a double, 383.295 in decimals: 383.30).
 */
export function multiplyOre(a: number, b: number): number {
  if (!Number.isFinite(a) || !Number.isFinite(b)) return Number.NaN;
  if (a === 0 || b === 0) return 0;
  const [da, sa] = decimalDigits(a);
  const [db, sb] = decimalDigits(b);
  const product = da * db;
  const scale = sa + sb;
  let ore: bigint;
  if (scale <= 2) {
    ore = product * pow10(2 - scale);
  } else {
    const divisor = pow10(scale - 2);
    ore = product / divisor;
    if ((product % divisor) * BigInt(2) >= divisor) ore += BigInt(1);
  }
  // Parsed from the decimal string: the nearest double to the exact öre amount.
  const magnitude = Number(`${ore.toString()}e-2`);
  // A plain 0 under half an öre, never -0, as roundOre.
  return a < 0 !== b < 0 && magnitude !== 0 ? -magnitude : magnitude;
}

const DOT_GROUPED = /^-?\d{1,3}(\.\d{3})+$/;
const COMMA_GROUPED = /^-?\d{1,3}(,\d{3})+$/;

/**
 * Parse a decimal number a person typed: an amount, or anything else with
 * decimals (a quantity, a unit price, an exchange rate, a percentage).
 *
 * Accepts what Swedish users actually enter: space-grouped thousands
 * ("12 345,67"), including the non-breaking and narrow no-break spaces that
 * sv-SE formatting and copied bank statements carry (\s covers U+00A0 and
 * U+202F), a decimal comma or dot, and a Unicode minus (U+2212) as well as a
 * hyphen. When both a comma and a dot appear, the last one is the decimal and
 * the other must group whole thousands ("1.234,56", "1,234.56"); anything
 * else ambiguous ("1.234.567", "12,3,4") is refused rather than guessed, since
 * a wrong guess moves the amount by a factor of a thousand.
 */
export function parseDecimalInput(
  input: string | null | undefined,
): number | null {
  if (input == null) return null;
  return parseAmountText(input.replace(/\s/g, "").replace(/−/g, "-"), false);
}

/**
 * The amount grammar both parsers share, on whitespace-free text: an optional
 * hyphen sign, digits, and at most one decimal mark. When both a comma and a
 * dot appear the last is the decimal and the other must group whole
 * thousands. `dotThousands` also reads a dot-only strict thousands grouping
 * ("1.234") as thousands rather than as a decimal.
 */
function parseAmountText(
  compact: string,
  dotThousands: boolean,
): number | null {
  if (dotThousands && DOT_GROUPED.test(compact)) {
    return finishAmount(compact.split(".").join(""), "");
  }
  const lastSep = Math.max(compact.lastIndexOf(","), compact.lastIndexOf("."));
  let whole = lastSep === -1 ? compact : compact.slice(0, lastSep);
  const fraction = lastSep === -1 ? "" : compact.slice(lastSep + 1);

  if (lastSep !== -1) {
    const groupSep = compact[lastSep] === "," ? "." : ",";
    if (whole.includes(groupSep)) {
      const grouped = groupSep === "." ? DOT_GROUPED : COMMA_GROUPED;
      if (!grouped.test(whole)) return null;
      whole = whole.split(groupSep).join("");
    }
  }
  return finishAmount(whole, fraction);
}

function finishAmount(whole: string, fraction: string): number | null {
  if (!/^-?\d*$/.test(whole) || !/^\d*$/.test(fraction)) return null;
  if (whole.replace("-", "") === "" && fraction === "") return null;

  const n = Number(fraction ? `${whole}.${fraction}` : whole);
  if (!Number.isFinite(n)) return null;
  return n === 0 ? 0 : n;
}

/**
 * Parse an amount a person typed or pasted into a form field, rounded to the
 * öre with `roundOre`. Same grammar as `parseDecimalInput`; null when the text
 * is not one unambiguous amount.
 */
export function parseAmountInput(
  input: string | null | undefined,
): number | null {
  const n = parseDecimalInput(input);
  if (n === null) return null;
  const rounded = roundOre(n);
  return rounded === 0 ? 0 : rounded;
}

const AMOUNT_INPUT_FORMAT = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
  useGrouping: false,
});

/**
 * An amount as the value of an amount field: rounded to the öre, two
 * decimals, no grouping, so `parseAmountInput` reads it back unchanged
 * ("1234,50"). `decimal` is ',' for the text fields Swedish users type into
 * and '.' for an <input type="number">, which only takes a dot. For an amount
 * shown rather than edited use `formatAmount` (lib/utils.ts).
 *
 * Replaces `n.toFixed(2)`, which rounds 1.005 down to "1.00" (the double
 * below 1.005) where `roundOre` gives 1.01.
 */
export function formatAmountInput(n: number, decimal: "," | "." = ","): string {
  const rounded = roundOre(n);
  const text = AMOUNT_INPUT_FORMAT.format(rounded === 0 ? 0 : rounded);
  return decimal === "," ? text.replace(".", ",") : text;
}
