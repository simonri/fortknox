/**
 * What an SIE import and an append say about a file against the books, for the Python port (import_export.api.20):
 * sie-continuity.ts, sie-result-transfer.ts, sie-append.ts and sie-amounts-without-target.ts.
 * record_import_export_sie_continuity.py records it.
 */

import type { SupabaseClient } from "@supabase/supabase-js";
import {
  findSIEAmountsWithoutTarget,
  type SIEAmountSelection,
  sieAccountsOfferedForMapping,
  sieAmountsWithoutTargetSentence,
} from "@/lib/import/sie-amounts-without-target";
import {
  appendConflictRefusal,
  appendInvalidRefusal,
  appendNothingNewRefusal,
  appendVoucherImbalance,
  invalidSkippedVouchers,
  planSIEAppend,
  type SIEAppendVerdictRow,
  selectSIEAppendEntries,
} from "@/lib/import/sie-append";
import {
  booksMatchFilePreviousYear,
  compareOpeningBalances,
  continuityNotices,
  continuityWarnings,
  fileOpeningBalanceByAccount,
  filePreviousClosingByAccount,
  findSourceOpeningBalanceEdits,
  storedOpeningBalances,
  totalDifference,
} from "@/lib/import/sie-continuity";
import type { SIEPreparedEntry } from "@/lib/import/sie-job-contract";
import { parseSIEFile } from "@/lib/import/sie-parser";
import {
  fileResultTransfer,
  resultTransferNotice,
} from "@/lib/import/sie-result-transfer";
import type {
  AccountMapping,
  OpeningBalanceContinuity,
  OpeningBalanceDifference,
  ParsedSIEFile,
  SIEBalance,
  SIEResultTransfer,
  SIEVoucher,
} from "@/lib/import/types";

type Lines = Pick<SIEVoucher, "lines">;

const toMappings = (mapped: [string, string][]) =>
  mapped.map(([source, target]) => ({
    sourceAccount: source,
    sourceName: source,
    targetAccount: target,
    targetName: target,
    confidence: 1,
    matchType: "exact",
    isOverride: false,
  })) as AccountMapping[];

/** One file's balances against one set of books, from the comparison to the Swedish lines. */
export function continuity(
  file: { opening: SIEBalance[]; closing: SIEBalance[] },
  books: [string, { debit: number; credit: number }][],
  mapped: [string, string][],
  told: Pick<
    OpeningBalanceContinuity,
    "carriedForward" | "bookedOpeningBalance" | "missingYears" | "noVouchers"
  >,
  year: { start: string; end: string },
): unknown {
  const mappings = toMappings(mapped);
  const opening = fileOpeningBalanceByAccount(file.opening, mappings);
  const previous = filePreviousClosingByAccount(file.closing, mappings);
  const differences = compareOpeningBalances(opening, new Map(books));
  const fileOpeningOff = booksMatchFilePreviousYear(
    differences,
    file,
    mappings,
  );
  const sourceEdits = findSourceOpeningBalanceEdits({
    openingBalances: file.opening,
    closingBalances: file.closing,
  });
  return {
    opening: Object.fromEntries(opening),
    previous: previous && Object.fromEntries(previous),
    differences,
    fileOpeningOff,
    sourceEdits,
    total: totalDifference(differences),
    ...continuityNotices({
      differences,
      noVouchers: told.noVouchers ? { from: year.start, to: year.end } : null,
      fileOpeningOff,
    }),
    lines: continuityWarnings(
      { ...told, differences, fileOpeningOff, sourceEdits },
      year,
    ),
  };
}

export function stored(rows: unknown): unknown {
  return storedOpeningBalances(rows);
}

export function resultTransfer(
  differences: OpeningBalanceDifference[],
  accounts: { result: string; carry: string; retained: string },
): unknown {
  return fileResultTransfer(differences, accounts);
}

export function transferNotice(transfer: SIEResultTransfer): unknown {
  return resultTransferNotice(transfer);
}

/** One group of an append and the three refusals it can end in. */
export function appendGroup(
  entries: SIEPreparedEntry[],
  verdicts: SIEAppendVerdictRow[],
  vouchers: Lines[],
  mapped: [string, string][],
  options: {
    includePossibleDuplicates?: boolean;
    seriesMap?: Record<string, string>;
  },
  skipped: Parameters<typeof invalidSkippedVouchers>[0],
): unknown {
  const accountMap = new Map(mapped);
  const group = selectSIEAppendEntries(
    entries,
    new Map(verdicts.map((row) => [row.sourceOrdinal, row])),
    (ordinal) => vouchers[ordinal],
    accountMap,
    options,
  );
  const invalid = [...invalidSkippedVouchers(skipped), ...group.invalid];
  return {
    imbalances: vouchers.map((voucher) =>
      appendVoucherImbalance(voucher, accountMap),
    ),
    group,
    conflict: appendConflictRefusal(group.conflicts),
    invalid: appendInvalidRefusal(invalid),
    nothingNew: appendNothingNewRefusal(
      group.present,
      group.possibleDuplicatesSkipped,
    ),
  };
}

/** Every filter returns the query itself; awaiting it gives the table's rows. */
function answering(rows: Record<string, unknown[]>): SupabaseClient {
  const query = (data: unknown[]): unknown => {
    let single = false;
    const proxy: unknown = new Proxy(
      {},
      {
        get: (_target, name) => {
          if (name === "then")
            return (resolve: (value: unknown) => void) =>
              resolve({ data: single ? (data[0] ?? null) : data, error: null });
          return () => {
            if (name === "maybeSingle") single = true;
            return proxy;
          };
        },
      },
    );
    return proxy;
  };
  return {
    from: (table: string) => query(rows[table] ?? []),
    rpc: (name: string, args: { p_entries?: SIEPreparedEntry[] }) =>
      query(
        name === "sie_append_plan"
          ? (args.p_entries ?? []).map((entry) => ({
              sourceOrdinal: entry.sourceOrdinal,
              verdict: "new",
              entryId: null,
              voucher: null,
            }))
          : (rows[name] ?? []),
      ),
  } as unknown as SupabaseClient;
}

/**
 * The two refusals sie-append.ts keeps to itself, read off planSIEAppend over books that answer what the case says: the
 * year opens on `books`, and the company is locked through `lockedThrough`.
 */
export async function planRefusal(
  opening: { account: string; amount: number }[],
  books: { account_number: string; debit: number; credit: number }[],
  lockedThrough: string | null,
  day: string,
): Promise<unknown> {
  const accounts = [
    ...new Set([
      "1930",
      "3001",
      ...opening.map((row) => row.account),
      ...books.map((row) => row.account_number),
    ]),
  ];
  const parsed = {
    header: { program: "Fortnox" },
    accounts: [],
    openingBalances: opening.map((row) => ({ ...row, yearIndex: 0 })),
    closingBalances: [],
    resultBalances: [],
    vouchers: [
      {
        series: "A",
        number: 1,
        date: new Date(`${day}T00:00:00`),
        description: "Försäljning",
        lines: [
          { account: "1930", amount: 100 },
          { account: "3001", amount: -100 },
        ],
      },
    ],
    dimensions: [],
    dimensionValues: [],
    issues: [],
    stats: { fiscalYearStart: "2025-01-01", fiscalYearEnd: "2025-12-31" },
  } as unknown as ParsedSIEFile;
  const plan = await planSIEAppend(
    answering({
      fiscal_periods: [
        {
          id: "fp-1",
          name: "2025",
          period_start: "2025-01-01",
          period_end: "2025-12-31",
          is_closed: false,
        },
      ],
      sie_imports: [{ id: "import-1" }],
      companies: [{ entity_type: "aktiebolag" }],
      company_settings: [{ bookkeeping_locked_through: lockedThrough }],
      compute_prior_opening_balances: books,
    }),
    "company-1",
    parsed,
    toMappings(accounts.map((account) => [account, account])),
  );
  return plan.refusal;
}

export function withoutTarget(
  content: string,
  mapped: string[],
  selection: SIEAmountSelection,
): unknown {
  const parsed = parseSIEFile(content);
  const rows = findSIEAmountsWithoutTarget(parsed, new Set(mapped), selection);
  return {
    rows,
    sentence: rows.length > 0 ? sieAmountsWithoutTargetSentence(rows) : null,
    offered: sieAccountsOfferedForMapping(parsed.accounts, [parsed]).map(
      (account) => account.number,
    ),
  };
}
