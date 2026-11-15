/**
 * Oracle for the typed bookkeeping/dimension error classes that platform.api.04 copied into
 * api.bookkeeping.service / api.dimensions.service as stubs (RULINGS 2026-11-15 ruling 1: each stub is pinned to the
 * TS by a parity test). Recorded by record_platform_errors.py into stub_error_classes.expected.json.gz.
 *
 * For every exported Error subclass of lib/bookkeeping/errors.ts (which re-exports dimension-errors.ts) it records,
 * from one instance built with the sample arguments below: the class name, `name`, `code`, the own enumerable keys
 * (Object.keys: the fields `{...err}` spreads into details) and isBookkeepingError. A new Error subclass without
 * sample arguments here fails the recording, so the pin cannot silently miss a class.
 */

import * as errors from "@/lib/bookkeeping/errors";

const SAMPLE_ARGS: Record<string, unknown[]> = {
  AccountsNotInChartError: [["2641", "1930"]],
  JournalEntryNotBalancedError: [100, 80, "correction"],
  JournalLineNegativeAmountError: ["1930", -5, 0],
  JournalLineBothSidesNonZeroError: ["1930", 5, 5],
  FiscalPeriodNotFoundError: [],
  EntryDateOutsideFiscalPeriodError: [
    "2026-01-05",
    "FY 2025",
    "2025-01-01",
    "2025-12-31",
  ],
  JournalEntryNotFoundError: [],
  CannotReverseNonPostedError: ["draft"],
  CannotReverseStornoError: ["storno"],
  CannotCorrectNonPostedError: ["draft"],
  CannotEditNonDraftError: ["posted"],
  CannotCancelNonDraftError: ["posted"],
  EntryAlreadyReversedError: [],
  CurrencyRevaluationAlreadyExistsError: [],
  AssetOpeningChangedError: [],
  AssetDepreciationRefusedError: ["already_posted"],
  MeaninglessCorrectionError: ["no_date_change"],
  CorrectionChainTooDeepError: [4, "A-12"],
  NoOpenPeriodForDateError: ["2026-01-05"],
  TargetPeriodClosedError: ["2026-01-05"],
  TargetPeriodLockedError: ["2026-01-05", "2026-03-31"],
  InvalidMappingResultError: ["1930", null],
  BookkeepingDatabaseError: ["commit_entry", "some cause", "23505"],
  DimensionValidationError: [
    [
      {
        sie_dim_no: "6",
        code: "P1",
        reason: "unknown_value",
        dimension_name: "Projekt",
      },
    ],
  ],
  MandatoryDimensionMissingError: [
    [{ account_number: "4010", sie_dim_no: "6", dimension_name: "Projekt" }],
  ],
};

export interface ErrorClassRecord {
  className: string;
  name: string;
  code: unknown;
  keys: string[];
  isBookkeepingError: boolean;
}

function describe(className: string, instance: Error): ErrorClassRecord {
  return {
    className,
    name: instance.name,
    code: (instance as unknown as { code?: unknown }).code,
    keys: Object.keys(instance),
    isBookkeepingError: errors.isBookkeepingError(instance),
  };
}

/** Every exported Error subclass, in export order. */
export function errorClasses(): ErrorClassRecord[] {
  const out: ErrorClassRecord[] = [];
  for (const [exportName, value] of Object.entries(errors)) {
    if (typeof value !== "function" || !(value.prototype instanceof Error))
      continue;
    const args = SAMPLE_ARGS[exportName];
    if (!args) throw new Error(`no sample arguments for ${exportName}`);
    const Cls = value as unknown as new (...a: unknown[]) => Error;
    out.push(describe(exportName, new Cls(...args)));
  }
  return out;
}

/** BookkeepingDatabaseError's code for a (cause, pgCode): conflictCode(cause) for PT409, else the generic code. */
export function bookkeepingDatabaseErrorCode(
  cause: string | null,
  pgCode: string | null,
): unknown {
  return new errors.BookkeepingDatabaseError(
    "commit_entry",
    cause ?? undefined,
    pgCode ?? undefined,
  ).code;
}
