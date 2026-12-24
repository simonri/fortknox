// Fortknox: web copy of oreSettlementResidual from Accounted's src/lib/bookkeeping/ore-rounding.ts, for lib/transactions/split-match.
import { ORE_ROUNDING_SETTLEMENT_MAX, roundOre } from "@/lib/money";

/**
 * The öresavrundning residual of a SEK settlement: roundOre(owedSek - bankSek)
 * when it is non-zero and strictly inside ORE_ROUNDING_SETTLEMENT_MAX, else 0
 * (an exact settlement, or a genuine difference of a krona or more, which is
 * never rounding).
 *
 *   > 0: the bank moved LESS than owed
 *   < 0: the bank moved MORE than owed
 */
export function oreSettlementResidual(
  owedSek: number,
  bankSek: number,
): number {
  const diff = roundOre(roundOre(owedSek) - roundOre(bankSek));
  return diff !== 0 && Math.abs(diff) < ORE_ROUNDING_SETTLEMENT_MAX ? diff : 0;
}
