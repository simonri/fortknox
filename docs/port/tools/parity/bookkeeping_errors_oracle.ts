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
  CannotReverseCollectedPaymentError: [],
  MigratedDeductionHeldByRequestError: ["inv-1"],
  ReversalHookMissingError: ["supplier_invoice_payment"],
  SupplierInvoiceRegistrationHasPaymentsError: ["si-1"],
  IssuedInvoiceStornoError: ["inv-1"],
  BookedSalaryRunStornoError: ["run-1"],
  WithdrawnInvoiceStornoError: ["inv-1", "paid"],
  SupplierInvoiceRegistrationCreditedError: ["si-1"],
  RegisteredExpenseClaimStornoError: ["ec-1"],
  PaidExpenseClaimStornoError: ["ec-1"],
  AssetComponentsChangedError: [],
  AssetComponentRefusedError: ["ASSET_LAST_COMPONENT"],
  AssetValueAdjustmentBlockedError: ["exceeds_carrying_amount"],
  K3TransitionBlockedError: ["not_k3"],
  K3TransitionInvalidError: ["invalid"],
  DeferredTaxAlreadyPostedError: [],
  ContractRevenueRefusedError: ["stale"],
  AccruedCostPeriodInvalidError: ["2026-01-01", "2026-03-31", "2026-03-15"],
  AccruedCostPeriodLockedError: [
    [{ date: "2025-12-31", reason: "period_is_closed" }],
  ],
  AccruedIncomePeriodInvalidError: ["2026-01-01", "2026-03-31", "2026-03-15"],
  AccruedIncomePeriodLockedError: [
    [{ date: "2025-12-31", reason: "period_is_closed" }],
  ],
  DeferralPeriodPastError: [
    "expense",
    "2026-01-01",
    "2026-01-31",
    "2026-03-15",
    "1710",
    "2990",
  ],
  CutoffCarryReversalDateError: ["2025-12-31", "2026-01-05"],
  KontantmetodCarryHasSettlementsError: ["inv-1"],
  CutoffCarryCorrectionRefusedError: [],
  OpeningBalanceCorrectionOwnFlowError: ["fp-1"],
  SalaryRunCorrectionOwnFlowError: ["run-1"],
  DepreciationCorrectionOwnFlowError: ["asset-1"],
  ImportVatWithoutBaseError: [["2615"], "Importmoms utan underlag"],
  CorrectionBankAccountChangedError: [
    "1930",
    ["1940"],
    "Bankkontot har ändrats",
  ],
  TransactionMissingSekValueError: ["tx-1", "EUR", "2026-01-05"],
  TransactionLinesNotBalancedError: ["tx-1", 100, 80, true],
  UnattendedCommitLimitExceededError: [12000, 10000],
  AccrualDraftPostedByScheduleError: ["je-1"],
  BookingReviewRequiredError: ["je-1"],
  BookingReviewLimitError: [12000, 10000],
  SIESourceVoucherTakenError: ["duplicate key", "A762"],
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

/** DeferralPeriodPastError in each direction: its code, its keys and the keys deferralPeriodPastDetails returns. */
export function deferralPeriodPast(direction: "expense" | "revenue"): unknown {
  const err = new errors.DeferralPeriodPastError(
    direction,
    "2026-01-01",
    "2026-01-31",
    "2026-03-15",
    null,
    direction === "expense" ? "2990" : "1790",
  );
  return {
    code: err.code,
    keys: Object.keys(err),
    details: Object.keys(errors.deferralPeriodPastDetails(err)),
  };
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
