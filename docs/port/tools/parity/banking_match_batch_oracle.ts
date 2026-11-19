/**
 * Oracle for banking.api.02's early port of src/lib/transactions/match-batch.ts: the allocation total check
 * matchTransactionBatch runs before the RPC (lines 296-299), in doubles. The statements are the function's own,
 * copied verbatim, with roundOre imported from Accounted; the allocations and the transaction become arguments and
 * the refusal becomes `code` (null when the check passes). Results are raw numbers, so -0 is compared.
 * Recorded by docs/port/tools/parity/record_banking_match_batch.py.
 */

import { roundOre } from "@/lib/money";

export function allocationTotalGate(
  amounts: number[],
  transactionAmount: number,
): unknown {
  const allocations = amounts.map((amount) => ({ amount }));
  const transaction = { amount: transactionAmount };

  const totalAllocated = roundOre(
    allocations.reduce((sum, a) => sum + a.amount, 0),
  );
  const txAbs = Math.abs(transaction.amount);
  if (totalAllocated - txAbs > 0.005)
    return {
      code: "BATCH_AMOUNT_EXCEEDS_TX",
      total_allocated: totalAllocated,
      transaction_amount: txAbs,
    };
  if (txAbs - totalAllocated > 0.005)
    return {
      code: "BATCH_AMOUNT_BELOW_TX",
      total_allocated: totalAllocated,
      transaction_amount: txAbs,
    };
  return {
    code: null,
    total_allocated: totalAllocated,
    transaction_amount: txAbs,
  };
}
