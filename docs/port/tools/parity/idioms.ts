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
