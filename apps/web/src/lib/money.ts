/**
 * roundOre of Accounted's src/lib/money.ts (platform, platform.api.06; the API side is api.money), copied under the
 * web-copy rule for BookDirectlyDialog's balancing fill (integrations_core.web.03). Only the helpers a web file
 * imports are copied; the rest of the module stays API-side.
 */

/**
 * Shift a double by `exp` decimal places without re-entering binary
 * arithmetic.
 *
 * The exponent is edited in the number's own shortest round-trip decimal
 * string, so 10.075 becomes exactly 1007.5. Multiplying by 100 instead would
 * reintroduce the representation error we are trying to step around: the
 * double nearest 10.075 times 100 is 1007.4999999999999.
 *
 * Only finite numbers may reach this: `String(NaN)` yields 'NaN', and
 * `Number('NaNe2')` is NaN, so callers guard first.
 */
function shiftDecimal(n: number, exp: number): number {
  const [mantissa, e] = String(n).split("e");
  return Number(`${mantissa}e${e ? Number(e) + exp : exp}`);
}

/**
 * Round a SEK amount to the nearest öre (two decimal places), half away from
 * zero for positive amounts and half toward positive infinity for negative
 * ones (see the negative rule below).
 *
 * Naive `Math.round(x * 100) / 100` fails on exact-half values like 1.005
 * because IEEE-754 stores 1.005 as 1.00499999…, so multiplying by 100 yields
 * 100.49999… and Math.round drops it to 100 instead of 101.
 *
 * Negative exact halves round toward positive infinity: `roundOre(-1.005)` is
 * -1.00, not -1.01. That is `Math.round`'s own asymmetry and it is deliberate,
 * pinned by a test.
 *
 * Zero is special-cased so negative-zero inputs preserve their sign through the
 * round trip; non-finite inputs pass through untouched because the decimal
 * shift cannot represent them. A negative smaller than half an öre collapses to
 * a plain 0, not -0, so it can never surface as "-0,00 kr" in a report.
 */
export function roundOre(n: number): number {
  if (n === 0 || !Number.isFinite(n)) return n;
  return shiftDecimal(Math.round(shiftDecimal(n, 2)), -2);
}
