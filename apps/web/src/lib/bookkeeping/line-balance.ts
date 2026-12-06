import { roundOre, sumOre } from "@/lib/money";

/**
 * The browser part of Accounted's src/lib/bookkeeping/line-balance.ts (bookkeeping.api.15's row): the balance rule
 * the settings opening-balance review reads, copied as a web lib by tenancy.delta.04 (EXECUTOR's web-copy rule).
 * storedLineValues, which the engine writes through, stays with bookkeeping's server port.
 */

export type LineAmount = number | string | null | undefined;

export interface BalanceLine {
  debit_amount?: LineAmount;
  credit_amount?: LineAmount;
}

export interface LineBalance {
  /** Sum of the debits as stored, each line in whole öre. */
  totalDebit: number;
  /** Sum of the credits as stored, each line in whole öre. */
  totalCredit: number;
  /** totalDebit - totalCredit, to the öre. */
  difference: number;
  /** Debits equal credits and both are above zero: what may post (CLAUDE.md hard rule 3). */
  balanced: boolean;
}

/**
 * One side of one line as journal_entry_lines stores it: to the öre. A form's
 * text amount reads as parseFloat reads it; an empty or unreadable amount is 0.
 */
export function storedLineAmount(amount: LineAmount): number {
  const value = typeof amount === "string" ? Number.parseFloat(amount) : amount;
  return roundOre(value || 0);
}

/**
 * Whether a set of journal lines balances: the one balance rule of every door,
 * the engine, the routes, the dialogs and the imports. No engine or Supabase
 * import, so the browser runs it too.
 *
 * It answers for the amounts the lines store. The engine rounds each line to
 * the öre before insert (storedLineAmount) and the balance trigger sums what
 * was stored, so summing the raw lines and rounding the sum answered another
 * question: 100,004 + 100,004 against 200,01 balances as raw numbers and stores
 * 200,00 against 200,01. The caller got a failed commit where it should have
 * had a refusal. The trigger stays the floor; this says beforehand what it
 * will say.
 */
export function lineBalance(lines: ReadonlyArray<BalanceLine>): LineBalance {
  const totalDebit = sumOre(
    lines.map((line) => storedLineAmount(line.debit_amount)),
  );
  const totalCredit = sumOre(
    lines.map((line) => storedLineAmount(line.credit_amount)),
  );
  const difference = roundOre(totalDebit - totalCredit);
  return {
    totalDebit,
    totalCredit,
    difference,
    balanced: difference === 0 && totalDebit > 0,
  };
}
