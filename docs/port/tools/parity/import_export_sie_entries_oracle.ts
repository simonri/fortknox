/**
 * What an SIE import books from a file, for the Python port (import_export.api.10): Accounted's parser reads the file, and
 * sie-import.ts previews it, prepares its vouchers in two groups and builds the opening balance and the migration
 * adjustment. record_import_export_sie_entries.py records it.
 */

import {
  buildSIEMigrationAdjustmentEntry,
  buildSIEOpeningBalanceEntry,
  computeVoucherNumberRanges,
  generateImportPreview,
  prepareSIEVouchers,
  resultClosingMovementsOf,
  seriesNumberedInOrder,
  validateIBBalance,
} from "@/lib/import/sie-import";
import { parseSIEFile } from "@/lib/import/sie-parser";
import type { AccountMapping, SIEVoucher } from "@/lib/import/types";

function localDay(date: Date): string {
  const pad = (part: number) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

export function entries(
  content: string,
  mapped: [string, string][],
  accumulating: string[] | null,
  differenceAccount: string,
): unknown {
  const parsed = parseSIEFile(content);
  const accountMap = new Map(mapped);
  const mappings = mapped.map(([source, target]) => ({
    sourceAccount: source,
    sourceName: source,
    targetAccount: target,
    targetName: target,
    confidence: source === target ? 1 : 0.5,
    matchType: target ? "exact" : "manual",
    isOverride: false,
  })) as AccountMapping[];

  const ib = validateIBBalance(parsed, accountMap);
  const opening = buildSIEOpeningBalanceEntry(
    "fp-1",
    parsed,
    accountMap,
    ib.roundingAdjustment,
    "IB",
    differenceAccount,
    accumulating ? { accumulating: new Set(accumulating) } : {},
  );

  const inOrder = seriesNumberedInOrder(parsed.vouchers);
  const half = Math.floor(parsed.vouchers.length / 2);
  const prepare = (
    vouchers: SIEVoucher[],
    startOrdinal: number,
    before?: ReturnType<typeof prepareSIEVouchers>,
  ) =>
    prepareSIEVouchers({ ...parsed, vouchers }, accountMap, "A", "import-1", {
      startOrdinal,
      hasCurrentYearIb: opening !== null,
      accountIds: new Map([["1930", "id-1930"]]),
      numberedInOrder: new Set(inOrder),
      pendingNumberGaps: before?.pendingNumberGaps,
      lastSourceNumbers: before?.lastSourceNumbers,
    });
  const first = prepare(parsed.vouchers.slice(0, half), 0);
  const second = prepare(parsed.vouchers.slice(half), half, first);
  const prepared = [...first.preparedEntries, ...second.preparedEntries];
  const skipped = [...first.skippedDetails, ...second.skippedDetails];

  const movements = new Map<string, number>();
  for (const line of prepared.flatMap((entry) => entry.lines)) {
    movements.set(
      line.account_number,
      (movements.get(line.account_number) ?? 0) +
        line.debit_amount -
        line.credit_amount,
    );
  }
  const closing = resultClosingMovementsOf(
    prepared,
    parsed.stats.fiscalYearEnd,
    differenceAccount,
  );

  return JSON.parse(
    JSON.stringify({
      parsed: {
        ...parsed,
        vouchers: parsed.vouchers.map((voucher) => ({
          ...voucher,
          date: localDay(voucher.date),
        })),
      },
      preview: generateImportPreview(parsed, mappings),
      ib,
      opening,
      inOrder,
      groups: [first, second],
      ranges: computeVoucherNumberRanges(
        prepared.map((entry, index) => ({
          sourceId: entry.sourceId,
          series: entry.series,
          targetNumber: ((index * 7) % 11) + 1,
        })),
      ),
      movements: [...movements],
      closing: [...closing],
      adjustment: buildSIEMigrationAdjustmentEntry(
        "fp-1",
        parsed,
        accountMap,
        movements,
        skipped,
        undefined,
        closing,
      ),
    }),
  );
}
