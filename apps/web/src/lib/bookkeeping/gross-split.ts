// Web copy of netVat of Accounted's src/lib/bookkeeping/gross-split.ts, copied by parties.delta.02 for computeLineVat.
import { roundOre } from "@/lib/money";

const BASIS_POINTS = 10000;
/** Above float noise on rate * 10000, below any rate a document states. */
const FINER_THAN_A_BASIS_POINT = 1e-6;

/**
 * The VAT on a net amount, a beskattningsunderlag: the one VAT-on-net rule
 * every invoice line, import, reverse-charge purchase and prefill uses.
 * `rate` is a fraction (0.25).
 *
 *   vat = net × rate, to the nearest öre, an exact half öre up
 *
 * The arithmetic is in whole öre and basis points, so the rounding decides on
 * the exact amount. In floating point 2,75 kr at 6 % is 0,16499… instead of
 * 16,5 öre, and 0,58 kr at 25 % comes back from `× 100` below 14,5 öre: the
 * copies this replaced answered roundOre(net * rate) or
 * Math.round(net * rate * 100) / 100 and booked those amounts 1 öre apart
 * depending on the path.
 *
 * The net is taken to the öre first. A negative net rounds as roundOre does,
 * half toward plus infinity (-0,50 kr at 25 % is -0,12 kr), the rule every
 * rabatt row has been stored by. A rate of 0 or less has no VAT. A rate finer
 * than a basis point (a foreign seller's 9,975 %) has no whole-number form
 * here and stays on the float product: rounding it to 9,98 % would move the
 * VAT by far more than an öre.
 */
export function netVat(net: number, rate: number): number {
  const netOre = Math.round(roundOre(net) * 100);
  const bp = Math.round(rate * BASIS_POINTS);
  if (!(bp > 0) || netOre === 0) return 0;
  if (Math.abs(rate * BASIS_POINTS - bp) > FINER_THAN_A_BASIS_POINT)
    return roundOre((netOre / 100) * rate);
  // round(net × bp / 10000), half up, in integers (net × bp stays far below 2^53).
  return Math.floor((netOre * bp + BASIS_POINTS / 2) / BASIS_POINTS) / 100;
}
