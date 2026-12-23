"""Record lib/bookkeeping/errors.ts at the pin (bookkeeping.delta.20) through bookkeeping_errors_head_oracle.ts: every
typed error class's name, message, own fields and isBookkeepingError over sample arguments (every reason of the
reason-keyed classes, an unknown one too), bookkeepingErrorResponse's status and body for each, BookkeepingDatabaseError
over PT409, the bank-booking guard, the lock sentences and a plain failure, and the *FromRpc lookups,
sieSourceVoucherTaken and isBankBookingContextRefusal. Inputs are fixed, so a re-record reproduces the files.

  uv run python docs/port/tools/parity/record_bookkeeping_errors.py   (from services/api)
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record

ORACLE = "parity:bookkeeping_errors_head_oracle.ts"

BLOCKS = (
  "disposed period_locked before_acquisition not_at_balance_sheet_date later_depreciation_posted later_adjustment year_not_depreciated "
  + "history_incomplete no_write_down nothing_to_reverse goodwill_reversal components_changed exceeds_carrying_amount exceeds_write_down"
).split()
K3_BLOCKS = (
  "not_k3 already_started not_started committed has_splits period_locked asset_disposed asset_not_splittable asset_acquired_under_k3 "
  + "later_depreciation_posted asset_impaired asset_has_components split_in_use asset_changed"
).split()
COMPONENT_REFUSALS = (
  "ASSET_COMPONENT_NOT_FOUND",
  "ASSET_COMPONENT_NOT_ACTIVE",
  "ASSET_LAST_COMPONENT",
  "ASSET_COMPONENT_STATE_CHANGED",
  "ASSET_COMPONENT_IMPAIRED",
  "SOMETHING_ELSE",
)
MEANINGLESS = ("net_zero_per_account", "identical_to_original", "no_date_change", "negates_original", "currency_incomplete")
BLOCKED = [{"date": "2025-12-31", "reason": "period_is_closed"}, {"date": "2026-01-31", "reason": "company_lock_date_covers"}]
DB_CAUSES: list[list[object]] = [
  ["commit_entry", "some cause", "23505"],
  ["commit_entry", None, None],
  ["commit_entry", "DUPLICATE_VOUCHER", "PT409"],
  ["commit_entry", "BANK_BOOKING_CONTEXT_REQUIRED", "23514"],
  ["commit_entry", "BANK_BOOKING_CONTEXT_REQUIRED", "P0001"],
  ["commit_entry", 'Cannot write to locked/closed fiscal period "Räkenskapsår 2025"', "P0001"],
  ["commit_deferred_tax", "Cannot commit deferred tax in a locked or closed fiscal period", "23514"],
  ["commit_entry", "Bookkeeping is locked through 2025-12-31", "23514"],
  ["commit_entry", "Bokföringen är låst t.o.m. 2025-12-31", "P0001"],
  ["commit_entry", "Fiscal period is locked for tax adjustments", "P0001"],
]

CLASSES: list[tuple[str, list[object]]] = [
  ("CannotReverseCollectedPaymentError", []),
  ("MigratedDeductionHeldByRequestError", ["inv-1"]),
  ("ReversalHookMissingError", ["supplier_invoice_payment"]),
  ("SupplierInvoiceRegistrationHasPaymentsError", ["si-1"]),
  ("IssuedInvoiceStornoError", ["inv-1"]),
  ("BookedSalaryRunStornoError", ["run-1"]),
  ("WithdrawnInvoiceStornoError", ["inv-1", "credited"]),
  ("SupplierInvoiceRegistrationCreditedError", ["si-1"]),
  ("RegisteredExpenseClaimStornoError", ["ec-1"]),
  ("PaidExpenseClaimStornoError", ["ec-1"]),
  ("AssetComponentsChangedError", []),
  *[("AssetComponentRefusedError", [r]) for r in COMPONENT_REFUSALS],
  *[("AssetValueAdjustmentBlockedError", [b]) for b in (*BLOCKS, "unknown_block")],
  *[("K3TransitionBlockedError", [b]) for b in (*K3_BLOCKS, "unknown_block")],
  ("K3TransitionInvalidError", ["Övergångsdagen måste vara räkenskapsårets första dag."]),
  ("DeferredTaxAlreadyPostedError", []),
  *[("ContractRevenueRefusedError", [r]) for r in ("not_k3", "stale", "later_year", "unknown")],
  *[("MeaninglessCorrectionError", [r]) for r in MEANINGLESS],
  ("AccruedCostPeriodInvalidError", ["2026-01-01", "2026-03-31", "2026-03-15"]),
  ("AccruedCostPeriodLockedError", [BLOCKED]),
  ("AccruedIncomePeriodInvalidError", ["2026-01-01", "2026-03-31", "2026-03-15"]),
  ("AccruedIncomePeriodLockedError", [BLOCKED[:1]]),
  ("DeferralPeriodPastError", ["expense", "2026-01-01", "2026-01-31", "2026-03-15", "1710", "2990"]),
  ("DeferralPeriodPastError", ["revenue", "2026-01-01", "2026-01-31", "2026-03-15", None, "1790"]),
  ("CutoffCarryReversalDateError", ["2025-12-31", "2026-01-05"]),
  ("KontantmetodCarryHasSettlementsError", ["inv-1"]),
  ("CutoffCarryCorrectionRefusedError", []),
  ("OpeningBalanceCorrectionOwnFlowError", ["fp-1"]),
  ("SalaryRunCorrectionOwnFlowError", ["run-1"]),
  ("DepreciationCorrectionOwnFlowError", ["asset-1"]),
  ("ImportVatWithoutBaseError", [["2615", "2625"], "Importmoms utan underlag"]),
  ("CorrectionBankAccountChangedError", ["1930", ["1940", "1941"], "Bankkontot har ändrats"]),
  ("TransactionMissingSekValueError", ["tx-1", "CAD", "2026-01-05"]),
  ("TransactionLinesNotBalancedError", ["tx-1", 100.5, 80, True]),
  ("TransactionLinesNotBalancedError", ["tx-2", 0.1, 1e21, False]),
  ("UnattendedCommitLimitExceededError", [12000.5, 10000]),
  ("UnattendedCommitLimitExceededError", [None, 10000]),
  ("AccrualDraftPostedByScheduleError", ["je-1"]),
  ("AccrualDraftPostedByScheduleError", []),
  ("BookingReviewRequiredError", ["je-1"]),
  ("BookingReviewLimitError", [12000, 10000]),
  ("BookingReviewLimitError", [12000, None]),
  ("SIESourceVoucherTakenError", ["duplicate key", "A762"]),
  ("SIESourceVoucherTakenError", ["duplicate key", None]),
  *[("BookkeepingDatabaseError", args) for args in DB_CAUSES],
]

RPC_MESSAGES = (
  "ASSET_DISPOSED NOT_AT_BALANCE_SHEET_DATE LATER_DEPRECIATION_POSTED LATER_ADJUSTMENT_POSTED EXCEEDS_CARRYING_AMOUNT EXCEEDS_WRITE_DOWN "
  + "GOODWILL_REVERSAL_FORBIDDEN ASSET_COMPONENTS_CHANGED K3_TRANSITION_NOT_STARTED K3_TRANSITION_NOT_K3 K3_TRANSITION_COMMITTED "
  + "K3_TRANSITION_HAS_SPLITS ASSET_NOT_SPLITTABLE ASSET_ACQUIRED_UNDER_K3 ASSET_IMPAIRED ASSET_HAS_COMPONENTS TRANSITION_SPLIT_IN_USE "
  + "CONTRACT_REVENUE_NOT_K3 CONTRACT_REVENUE_STALE CONTRACT_REVENUE_LATER_YEAR_BOOKED stale not_k3 disposed"
).split() + [""]

IDX = '"journal_import_source_owned_idx"'
SIE_ERRORS: list[dict[str, object]] = [
  {
    "code": "23505",
    "message": f"duplicate key value violates unique constraint {IDX}",
    "details": "Key (company_id, fiscal_period_id, source_voucher_series, source_voucher_number)=(0b7c3a64-3f0e-4f6e-9d8e-1f2a3b4c5d6e, 1c8d4b75-4a1f-4a7f-8e9f-2a3b4c5d6e7f, A, 762) already exists.",
  },
  {
    "code": "23505",
    "message": f"duplicate key value violates unique constraint {IDX}",
    "details": "Key (company_id, fiscal_period_id, source_voucher_series, source_voucher_number)=(0b7c3a64-3f0e-4f6e-9d8e-1f2a3b4c5d6e, 1c8d4b75-4a1f-4a7f-8e9f-2a3b4c5d6e7f,  B , -3) already exists.",
  },
  {"code": "23505", "message": f"duplicate key value violates unique constraint {IDX}", "details": None},
  {"code": "23505", "message": f"duplicate key value violates unique constraint {IDX}"},
  {"code": "23505", "message": 'duplicate key value violates unique constraint "journal_entries_pkey"', "details": "Key (id)=(x) already exists."},
  {"code": "23514", "message": f"check {IDX}", "details": None},
  {"message": f"{IDX}"},
]


def main() -> None:
  record("errorInstance", [[name, args] for name, args in CLASSES], "errors_instances.expected.json.gz", ORACLE)
  record("errorResponse", [[name, args] for name, args in CLASSES], "errors_responses.expected.json.gz", ORACLE)
  for export in ("valueAdjustmentBlockFromRpc", "k3TransitionBlockFromRpc", "contractRevenueRefusalFromRpc"):
    record(export, [[m] for m in RPC_MESSAGES], f"errors_{export}.expected.json.gz", ORACLE)
  record("sieSourceVoucherTaken", [[e] for e in SIE_ERRORS], "errors_sie_source_voucher_taken.expected.json.gz", ORACLE)
  refusals = [["23514", "BANK_BOOKING_CONTEXT_REQUIRED"], ["23514", "other"], ["P0001", "BANK_BOOKING_CONTEXT_REQUIRED"], [None, None]]
  record("isBankBookingContextRefusal", refusals, "errors_is_bank_booking_context_refusal.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
