/**
 * Oracle for two accounting/format outputs of banking.api.01's routes, recorded at the banking gate:
 * - ensureFiscalPeriod's räkenskapsår (src/lib/transactions/categorize-core.ts and the categorize route's copy, the
 *   same statements, copied verbatim): start year, period_start, period_end (last day of the end month) and name;
 * - the book route's TRANSACTION_BOOK_BANK_LINE_DIRECTION texts (src/app/api/transactions/[id]/book/route.ts, copied
 *   verbatim) with formatCurrency imported from Accounted.
 * Recorded by docs/port/tools/parity/record_banking_gate.py.
 */

import { formatCurrency } from "@/lib/utils";

export function fiscalPeriodForDate(
  date: string,
  fiscalYearStartMonth: number,
): unknown {
  const txDate = new Date(date);
  const txMonth = txDate.getMonth() + 1;
  const txYear = txDate.getFullYear();

  let periodStartYear: number;
  if (fiscalYearStartMonth === 1) {
    periodStartYear = txYear;
  } else if (txMonth >= fiscalYearStartMonth) {
    periodStartYear = txYear;
  } else {
    periodStartYear = txYear - 1;
  }

  const startMonth = String(fiscalYearStartMonth).padStart(2, "0");
  const periodStart = `${periodStartYear}-${startMonth}-01`;

  const endYear =
    fiscalYearStartMonth === 1 ? periodStartYear : periodStartYear + 1;
  const endMonth = fiscalYearStartMonth === 1 ? 12 : fiscalYearStartMonth - 1;
  const lastDay = new Date(endYear, endMonth, 0).getDate();
  const periodEnd = `${endYear}-${String(endMonth).padStart(2, "0")}-${String(lastDay).padStart(2, "0")}`;

  const periodName =
    fiscalYearStartMonth === 1
      ? `Räkenskapsår ${periodStartYear}`
      : `Räkenskapsår ${periodStartYear}/${endYear}`;

  return { period_start: periodStart, period_end: periodEnd, name: periodName };
}

export function bankLineDirectionRefusal(
  txAmount: number,
  currency: string | null,
  settlementAccount: string,
): unknown {
  const transaction = { amount: txAmount, currency };
  const withdrawal = transaction.amount < 0;
  const amount = formatCurrency(
    Math.abs(transaction.amount),
    transaction.currency as string,
  );
  return {
    message_sv: withdrawal
      ? `Transaktionen är ett uttag på ${amount} från bankkontot, så konto ${settlementAccount} ska stå i kredit. Lägg beloppet i kredit på ${settlementAccount}, eller kontrollera transaktionen om pengarna i själva verket kom in på kontot.`
      : `Transaktionen är en insättning på ${amount} till bankkontot, så konto ${settlementAccount} ska stå i debet. Lägg beloppet i debet på ${settlementAccount}, eller kontrollera transaktionen om pengarna i själva verket gick ut från kontot.`,
    message_en: withdrawal
      ? `The transaction is a withdrawal of ${amount} from the bank account, so account ${settlementAccount} must be credited. Credit ${settlementAccount}, or check the transaction if the money in fact came into the account.`
      : `The transaction is a deposit of ${amount} into the bank account, so account ${settlementAccount} must be debited. Debit ${settlementAccount}, or check the transaction if the money in fact left the account.`,
    required_side: withdrawal ? "credit" : "debit",
  };
}
