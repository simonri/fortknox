"""Port of src/lib/bookkeeping/__tests__/errors.test.ts (45 cases): the typed bookkeeping errors, isBookkeepingError,
isAccountsNotInChartError and the structured responses (api.bookkeeping.service).

DimensionValidationError, MandatoryDimensionMissingError and formatDimensionValidationIssues are ledger's
(api.dimensions.errors). TransactionMissingSekValueError is new at f55bc8614 (errors.ts, bookkeeping.delta.20), a
PortStub class until then: its four cases are strict xfails behind that pin.
"""

import json
from typing import Any

import structlog
from api.bookkeeping.service import (
  AccountsNotInChartError,
  BookkeepingDatabaseError,
  CannotCorrectNonPostedError,
  CannotReverseNonPostedError,
  CurrencyRevaluationAlreadyExistsError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  InvalidMappingResultError,
  JournalEntryNotBalancedError,
  JournalEntryNotFoundError,
  JournalLineBothSidesNonZeroError,
  JournalLineNegativeAmountError,
  accounts_not_in_chart_response,
  bookkeeping_error_response,
  is_accounts_not_in_chart_error,
  is_bookkeeping_error,
)
from api.common.errors import error_response, get_structured_error
from api.dimensions.service import DimensionValidationError, MandatoryDimensionMissingError, format_dimension_validation_issues
from api.tests.port_manifest import behind_pin

ERRORS_HEAD = behind_pin("files", "src/lib/bookkeeping/errors.ts", "TransactionMissingSekValueError (agent feedback seq 887729)")


def body(response: Any) -> dict[str, Any]:
  return json.loads(response.body)


class TestTypedBookkeepingErrors:
  def test_accounts_not_in_chart_error_carries_sorted_deduped_account_numbers(self) -> None:
    err = AccountsNotInChartError(["2641", "1930", "1930", "1510"])
    assert (err.code, err.name) == ("ACCOUNTS_NOT_IN_CHART", "AccountsNotInChartError")
    assert err.accountNumbers == ["1510", "1930", "2641"]
    assert isinstance(err, Exception)

  def test_accounts_not_in_chart_error_ordering_is_deterministic_across_input_permutations(self) -> None:
    sets = [["5410", "2641"], ["2641", "5410"], ["5410", "5410", "2641", "2641"], ["2641", "2641", "5410"]]
    for numbers in sets:
      assert AccountsNotInChartError(numbers).accountNumbers == ["2641", "5410"]
    assert str(AccountsNotInChartError(["5410", "2641"])) == str(AccountsNotInChartError(["2641", "5410"]))

  def test_accounts_not_in_chart_error_sorts_numerically_not_by_utf16_code_units(self) -> None:
    assert AccountsNotInChartError(["1930", "245", "5410"]).accountNumbers == ["245", "1930", "5410"]

  def test_accounts_not_in_chart_error_tie_breaks_numerically_equal_strings_deterministically(self) -> None:
    assert AccountsNotInChartError(["245", "0245"]).accountNumbers == ["0245", "245"]

  def test_accounts_not_in_chart_error_preserves_order_across_multiple_calls_with_same_data(self) -> None:
    calls = [AccountsNotInChartError(["5410", "1930", "2641"]).accountNumbers for _ in range(5)]
    assert all(call == calls[0] for call in calls)

  def test_journal_entry_not_balanced_error_preserves_amounts_and_kind(self) -> None:
    err = JournalEntryNotBalancedError(100, 80, "correction")
    assert (err.code, err.totalDebit, err.totalCredit, err.kind) == ("JOURNAL_ENTRY_NOT_BALANCED", 100, 80, "correction")
    assert "100" in str(err)
    assert "80" in str(err)

  def test_journal_entry_not_balanced_error_defaults_kind_to_draft(self) -> None:
    assert JournalEntryNotBalancedError(100, 80).kind == "draft"

  def test_fiscal_period_not_found_error_has_fixed_message(self) -> None:
    err = FiscalPeriodNotFoundError()
    assert (err.code, str(err)) == ("FISCAL_PERIOD_NOT_FOUND", "Fiscal period not found")

  def test_entry_date_outside_fiscal_period_error_carries_period_context(self) -> None:
    err = EntryDateOutsideFiscalPeriodError("2024-06-15", "FY 2025", "2025-01-01", "2025-12-31")
    assert err.code == "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
    assert (err.entryDate, err.periodName, err.periodStart, err.periodEnd) == ("2024-06-15", "FY 2025", "2025-01-01", "2025-12-31")

  def test_journal_entry_not_found_error_has_fixed_message(self) -> None:
    err = JournalEntryNotFoundError()
    assert (err.code, str(err)) == ("JOURNAL_ENTRY_NOT_FOUND", "Journal entry not found")

  def test_cannot_reverse_non_posted_error_carries_current_status(self) -> None:
    err = CannotReverseNonPostedError("draft")
    assert (err.code, err.currentStatus) == ("CANNOT_REVERSE_NON_POSTED", "draft")

  def test_cannot_correct_non_posted_error_carries_current_status(self) -> None:
    err = CannotCorrectNonPostedError("reversed")
    assert (err.code, err.currentStatus) == ("CANNOT_CORRECT_NON_POSTED", "reversed")

  def test_entry_already_reversed_error_has_fixed_message(self) -> None:
    assert EntryAlreadyReversedError().code == "ENTRY_ALREADY_REVERSED"

  def test_currency_revaluation_already_exists_error_has_fixed_message(self) -> None:
    assert CurrencyRevaluationAlreadyExistsError().code == "CURRENCY_REVALUATION_ALREADY_EXISTS"

  def test_invalid_mapping_result_error_carries_mapping_details(self) -> None:
    err = InvalidMappingResultError(None, "3001")
    assert (err.code, err.debitAccount, err.creditAccount) == ("INVALID_MAPPING_RESULT", None, "3001")

  def test_bookkeeping_database_error_carries_operation_tag_and_cause(self) -> None:
    err = BookkeepingDatabaseError("commit_entry", "constraint violation")
    assert (err.code, err.operation, err.cause) == ("BOOKKEEPING_DATABASE_ERROR", "commit_entry", "constraint violation")
    assert "commit_entry" in str(err)
    assert "constraint violation" in str(err)

  def test_bookkeeping_database_error_handles_undefined_cause(self) -> None:
    err = BookkeepingDatabaseError("commit_entry", None)
    assert "commit_entry" in str(err)
    assert "undefined" not in str(err)

  def test_dimension_validation_error_carries_issues_and_a_swedish_message_naming_every_code(self) -> None:
    err = DimensionValidationError(
      [
        {"sie_dim_no": "6", "code": "P999", "reason": "unknown_value", "dimension_name": "Projekt"},
        {"sie_dim_no": "1", "code": "KS-GAMMAL", "reason": "archived_value", "dimension_name": "Kostnadsställe"},
        {"sie_dim_no": "9", "code": None, "reason": "unknown_dimension"},
      ]
    )
    assert (err.code, err.name) == ("DIMENSION_VALIDATION_FAILED", "DimensionValidationError")  # type: ignore[attr-defined]
    assert isinstance(err, Exception)
    assert len(err.issues) == 3  # type: ignore[attr-defined]
    assert 'Okänt värde "P999" i Projekt (dimension 6). Skapa värdet i registret först.' in str(err)
    assert '"KS-GAMMAL" i Kostnadsställe (dimension 1) är arkiverat: återaktivera värdet för att använda det.' in str(err)
    assert "Okänd dimension 9. Skapa dimensionen i registret först." in str(err)

  def test_dimension_validation_error_names_a_custom_dimension_never_kostnadsstalle_projekt(self) -> None:
    named = DimensionValidationError([{"sie_dim_no": "21", "code": "KB7", "reason": "unknown_value", "dimension_name": "Kostnadsbärare"}])
    assert str(named) == 'Okänt värde "KB7" i Kostnadsbärare (dimension 21). Skapa värdet i registret först.'
    unnamed = DimensionValidationError([{"sie_dim_no": "21", "code": "KB7", "reason": "archived_value"}])
    assert str(unnamed) == '"KB7" i dimension 21 är arkiverat: återaktivera värdet för att använda det.'
    assert "kostnadsställe/projekt" not in f"{named} {unnamed}".lower()

  def test_format_dimension_validation_issues_rebuilds_the_named_sentence_from_serialized_details(self) -> None:
    assert (
      format_dimension_validation_issues([{"sie_dim_no": "21", "code": "KB7", "reason": "unknown_value", "dimension_name": "Kostnadsbärare"}])
      == 'Okänt värde "KB7" i Kostnadsbärare (dimension 21). Skapa värdet i registret först.'
    )
    assert (
      format_dimension_validation_issues([{"sie_dim_no": "21", "code": "KB1", "reason": "archived_dimension", "dimension_name": "Kostnadsbärare"}])
      == '"KB1" i Kostnadsbärare (dimension 21): dimensionen är arkiverad. Återaktivera dimensionen för att använda värdet.'
    )
    # A malformed name is not trusted into the sentence.
    assert format_dimension_validation_issues([{"sie_dim_no": "21", "code": "KB7", "reason": "unknown_value", "dimension_name": 42}]) is None

  def test_mandatory_dimension_missing_error_names_account_and_dimension_without_a_dash(self) -> None:
    err = MandatoryDimensionMissingError([{"account_number": "4010", "sie_dim_no": "21", "dimension_name": "Kostnadsbärare"}])
    assert str(err) == "Konto 4010 kräver Kostnadsbärare: välj ett värde innan bokföring."
    assert "–" not in str(err)
    assert "—" not in str(err)


class TestIsAccountsNotInChartError:
  def test_returns_true_for_accounts_not_in_chart_error(self) -> None:
    assert is_accounts_not_in_chart_error(AccountsNotInChartError(["1930"])) is True

  def test_returns_false_for_other_errors(self) -> None:
    assert is_accounts_not_in_chart_error(Exception("plain")) is False
    assert is_accounts_not_in_chart_error(FiscalPeriodNotFoundError()) is False
    assert is_accounts_not_in_chart_error(None) is False


class TestJournalLineErrors:
  def test_negative_amount_carries_the_offending_line_and_maps_to_a_structured_400(self) -> None:
    err = JournalLineNegativeAmountError("3740", -0.25, 0)
    assert (err.code, err.accountNumber) == ("JOURNAL_LINE_NEGATIVE_AMOUNT", "3740")
    assert is_bookkeeping_error(err) is True
    response = bookkeeping_error_response(err)
    assert response.status_code == 400
    assert body(response)["error"]["code"] == "JOURNAL_LINE_NEGATIVE_AMOUNT"
    assert body(response)["error"]["details"] == {"accountNumber": "3740", "debitAmount": -0.25, "creditAmount": 0}

  def test_both_sides_carries_the_offending_line_and_maps_to_a_structured_400(self) -> None:
    err = JournalLineBothSidesNonZeroError("1930", 100, 100)
    assert (err.code, err.accountNumber) == ("JOURNAL_LINE_BOTH_SIDES_NONZERO", "1930")
    assert is_bookkeeping_error(err) is True
    response = bookkeeping_error_response(err)
    assert response.status_code == 400
    assert body(response)["error"]["code"] == "JOURNAL_LINE_BOTH_SIDES_NONZERO"
    assert body(response)["error"]["details"] == {"accountNumber": "1930", "debitAmount": 100, "creditAmount": 100}


class TestIsBookkeepingError:
  def test_returns_true_for_all_typed_bookkeeping_errors(self) -> None:
    for err in (
      AccountsNotInChartError(["1930"]),
      JournalEntryNotBalancedError(100, 80),
      FiscalPeriodNotFoundError(),
      EntryDateOutsideFiscalPeriodError("2024-06-15", "FY", "2025-01-01", "2025-12-31"),
      JournalEntryNotFoundError(),
      CannotReverseNonPostedError("draft"),
      CannotCorrectNonPostedError("draft"),
      EntryAlreadyReversedError(),
      CurrencyRevaluationAlreadyExistsError(),
      InvalidMappingResultError("1930", "3001"),
      BookkeepingDatabaseError("commit_entry", "x"),
    ):
      assert is_bookkeeping_error(err) is True

  def test_returns_true_for_a_dimension_validation_error(self) -> None:
    """The same case's DimensionValidationError assertion, apart while ledger's class is a stub."""
    assert is_bookkeeping_error(DimensionValidationError([{"sie_dim_no": "6", "code": "X", "reason": "unknown_value"}])) is True

  def test_returns_false_for_plain_error(self) -> None:
    assert is_bookkeeping_error(Exception("plain")) is False
    assert is_bookkeeping_error(None) is False
    assert is_bookkeeping_error("string") is False


class TestAccountsNotInChartResponse:
  def test_returns_400_with_swedish_message_and_account_numbers(self) -> None:
    response = accounts_not_in_chart_response(AccountsNotInChartError(["1930", "2641"]))
    assert response.status_code == 400
    error = body(response)["error"]
    assert error["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert "1930" in error["message"]
    assert "2641" in error["message"]
    assert error["account_numbers"] == ["1930", "2641"]


class TestBookkeepingErrorResponse:
  def test_returns_null_for_plain_error(self) -> None:
    assert bookkeeping_error_response(Exception("plain")) is None
    assert bookkeeping_error_response(None) is None
    assert bookkeeping_error_response("string") is None

  def test_returns_400_for_accounts_not_in_chart_error(self) -> None:
    response = bookkeeping_error_response(AccountsNotInChartError(["1930"]))
    assert response.status_code == 400
    assert (body(response)["error"]["code"], body(response)["error"]["account_numbers"]) == ("ACCOUNTS_NOT_IN_CHART", ["1930"])

  def test_returns_400_for_journal_entry_not_balanced_error_with_totals(self) -> None:
    response = bookkeeping_error_response(JournalEntryNotBalancedError(100, 80, "draft"))
    assert response.status_code == 400
    assert body(response)["error"]["code"] == "JOURNAL_ENTRY_NOT_BALANCED"
    assert body(response)["error"]["details"] == {"totalDebit": 100, "totalCredit": 80, "kind": "draft"}

  def test_returns_404_for_fiscal_period_not_found_error(self) -> None:
    response = bookkeeping_error_response(FiscalPeriodNotFoundError())
    assert (response.status_code, body(response)["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")

  def test_returns_400_for_entry_date_outside_fiscal_period_error_with_period_details(self) -> None:
    response = bookkeeping_error_response(EntryDateOutsideFiscalPeriodError("2024-06-15", "FY 2025", "2025-01-01", "2025-12-31"))
    assert response.status_code == 400
    assert body(response)["error"]["code"] == "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
    assert body(response)["error"]["details"] == {"entryDate": "2024-06-15", "periodName": "FY 2025", "periodStart": "2025-01-01", "periodEnd": "2025-12-31"}

  def test_returns_404_for_journal_entry_not_found_error(self) -> None:
    response = bookkeeping_error_response(JournalEntryNotFoundError())
    assert (response.status_code, body(response)["error"]["code"]) == (404, "JOURNAL_ENTRY_NOT_FOUND")

  def test_returns_400_for_cannot_reverse_non_posted_error_with_current_status(self) -> None:
    response = bookkeeping_error_response(CannotReverseNonPostedError("draft"))
    assert response.status_code == 400
    assert (body(response)["error"]["code"], body(response)["error"]["details"]) == ("CANNOT_REVERSE_NON_POSTED", {"currentStatus": "draft"})

  def test_returns_400_for_cannot_correct_non_posted_error_with_current_status(self) -> None:
    response = bookkeeping_error_response(CannotCorrectNonPostedError("reversed"))
    assert response.status_code == 400
    assert (body(response)["error"]["code"], body(response)["error"]["details"]) == ("CANNOT_CORRECT_NON_POSTED", {"currentStatus": "reversed"})

  def test_returns_409_for_entry_already_reversed_error(self) -> None:
    response = bookkeeping_error_response(EntryAlreadyReversedError())
    assert (response.status_code, body(response)["error"]["code"]) == (409, "ENTRY_ALREADY_REVERSED")

  def test_returns_409_for_currency_revaluation_already_exists_error(self) -> None:
    response = bookkeeping_error_response(CurrencyRevaluationAlreadyExistsError())
    assert (response.status_code, body(response)["error"]["code"]) == (409, "CURRENCY_REVALUATION_ALREADY_EXISTS")

  def test_returns_400_for_invalid_mapping_result_error_with_mapping_details(self) -> None:
    response = bookkeeping_error_response(InvalidMappingResultError(None, "3001"))
    assert response.status_code == 400
    assert (body(response)["error"]["code"], body(response)["error"]["details"]) == ("INVALID_MAPPING_RESULT", {"debitAccount": None, "creditAccount": "3001"})

  def test_returns_400_for_dimension_validation_error_with_issue_details_and_swedish_message(self) -> None:
    response = bookkeeping_error_response(
      DimensionValidationError([{"sie_dim_no": "6", "code": "P999", "reason": "unknown_value", "dimension_name": "Projekt"}])
    )
    assert response.status_code == 400
    error = body(response)["error"]
    assert error["code"] == "DIMENSION_VALIDATION_FAILED"
    assert error["message"] == 'Okänt värde "P999" i Projekt (dimension 6). Skapa värdet i registret först.'
    assert error["details"] == {"issues": [{"sie_dim_no": "6", "code": "P999", "reason": "unknown_value", "dimension_name": "Projekt"}]}

  def test_returns_500_for_bookkeeping_database_error_with_operation_tag(self) -> None:
    response = bookkeeping_error_response(BookkeepingDatabaseError("commit_entry", "constraint violation"))
    assert response.status_code == 500
    error = body(response)["error"]
    assert (error["code"], error["details"]) == ("BOOKKEEPING_DATABASE_ERROR", {"operation": "commit_entry"})
    assert "constraint violation" in error["message"]


# Agent feedback seq 887729: booking a foreign row with no SEK value is refused with a registered code whose
# remediation names the rate refresh.
@ERRORS_HEAD
class TestTransactionMissingSekValueError:
  @staticmethod
  def err() -> Any:
    from api.bookkeeping.service import TransactionMissingSekValueError

    return TransactionMissingSekValueError("tx-1", "CAD", "2026-09-30")

  def test_is_a_typed_bookkeeping_error_carrying_the_row_facts(self) -> None:
    assert self.err().code == "TX_MISSING_SEK_VALUE"
    assert self.err().name == "TransactionMissingSekValueError"
    assert is_bookkeeping_error(self.err()) is True

  def test_answers_400_with_the_row_facts_through_bookkeeping_error_response(self) -> None:
    response = bookkeeping_error_response(self.err())
    assert response is not None
    assert response.status_code == 400
    error = body(response)["error"]
    assert error["code"] == "TX_MISSING_SEK_VALUE"
    assert error["details"] == {"transactionId": "tx-1", "currency": "CAD", "date": "2026-09-30"}

  def test_reaches_agents_as_the_registered_code_with_swedish_text_and_the_refresh_remediation(self) -> None:
    structured = get_structured_error(self.err())
    assert structured.code == "TX_MISSING_SEK_VALUE"
    assert "saknar SEK-belopp och växelkurs" in str(structured.message_sv)
    assert structured.retryable is False
    assert isinstance(structured.remediation, dict)
    assert "refresh-exchange-rate" in structured.remediation["description"]

  def test_answers_400_with_details_through_the_route_error_dispatch(self) -> None:
    response = error_response(self.err(), structlog.get_logger())
    assert response.status_code == 400
    error = body(response)["error"]
    assert error["code"] == "TX_MISSING_SEK_VALUE"
    assert error["details"]["currency"] == "CAD"


# Fortknox addition (not in errors.test.ts): errors.ts exports each error code as a constant that other modules import
# (pending-operations' commit route compares against ACCOUNTS_NOT_IN_CHART), so they are spelled once, in the service.
EXPORTED_CODES = (
  "ACCOUNTS_NOT_IN_CHART",
  "JOURNAL_ENTRY_NOT_BALANCED",
  "JOURNAL_LINE_NEGATIVE_AMOUNT",
  "JOURNAL_LINE_BOTH_SIDES_NONZERO",
  "FISCAL_PERIOD_NOT_FOUND",
  "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD",
  "JOURNAL_ENTRY_NOT_FOUND",
  "CANNOT_REVERSE_NON_POSTED",
  "CANNOT_REVERSE_STORNO",
  "CANNOT_REVERSE_COLLECTED_PAYMENT",
  "CANNOT_CORRECT_NON_POSTED",
  "CANNOT_EDIT_NON_DRAFT",
  "CANNOT_CANCEL_NON_DRAFT",
  "ENTRY_ALREADY_REVERSED",
  "MIGRATED_DEDUCTION_HELD_BY_REQUEST",
  "REVERSAL_HOOK_MISSING",
  "SI_REGISTRATION_STORNO_HAS_PAYMENTS",
  "INVOICE_STORNO_ISSUED",
  "SALARY_RUN_STORNO_BOOKED",
  "INVOICE_STORNO_WITHDRAWN",
  "SI_REGISTRATION_STORNO_CREDITED",
  "EXPENSE_CLAIM_STORNO_REGISTERED",
  "EXPENSE_CLAIM_STORNO_PAID",
  "CURRENCY_REVALUATION_ALREADY_EXISTS",
  "ASSET_DEPRECIATION_REFUSED",
  "INVALID_MAPPING_RESULT",
  "TX_MISSING_SEK_VALUE",
  "TX_LINES_NOT_BALANCED",
  "BOOKKEEPING_DATABASE_ERROR",
  "BANK_BOOKING_CONTEXT_REQUIRED",
  "MEANINGLESS_CORRECTION",
  "CORRECTION_CHAIN_TOO_DEEP",
  "NO_OPEN_PERIOD_FOR_DATE",
  "TARGET_PERIOD_CLOSED",
  "TARGET_PERIOD_LOCKED",
  "SI_ACCRUED_COST_PERIOD_INVALID",
  "SI_ACCRUED_COST_PERIOD_LOCKED",
  "INVOICE_ACCRUED_INCOME_PERIOD_INVALID",
  "INVOICE_ACCRUED_INCOME_PERIOD_LOCKED",
  "SI_PREPAID_COST_PERIOD_PAST",
  "INVOICE_DEFERRED_INCOME_PERIOD_PAST",
  "CUTOFF_CARRY_REVERSAL_DATE",
  "KONTANTMETOD_CARRY_HAS_SETTLEMENTS",
  "CUTOFF_CARRY_CORRECTION_REFUSED",
  "OPENING_BALANCE_CORRECTION_OWN_FLOW",
  "SALARY_RUN_CORRECTION_OWN_FLOW",
  "DEPRECIATION_CORRECTION_OWN_FLOW",
  "IMPORT_VAT_WITHOUT_BASE",
  "CORRECTION_BANK_ACCOUNT_CHANGED",
  "UNATTENDED_COMMIT_LIMIT_EXCEEDED",
  "BOOKING_REVIEW_REQUIRED",
  "ACCRUAL_DRAFT_POSTED_BY_SCHEDULE",
  "BOOKING_REVIEW_LIMIT",
)
# Codes errors.ts exports that no class carries as its own: the bank-booking guard's (a BookkeepingDatabaseError code)
# and DeferralPeriodPastError's two, set per instance by direction.
NOT_A_CLASS_CODE = frozenset({"BANK_BOOKING_CONTEXT_REQUIRED", "SI_PREPAID_COST_PERIOD_PAST", "INVOICE_DEFERRED_INCOME_PERIOD_PAST"})


class TestExportedErrorCodes:
  def test_every_code_errors_ts_exports_is_a_module_constant_with_its_own_name_as_value(self) -> None:
    from api.bookkeeping import service

    assert len(EXPORTED_CODES) == 53
    for name in EXPORTED_CODES:
      assert getattr(service, name, None) == name, name

  def test_each_constant_is_the_code_of_exactly_one_error_class(self) -> None:
    from api.bookkeeping import service

    classes = [c for c in vars(service).values() if isinstance(c, type) and issubclass(c, service._BookkeepingError)]
    for name in EXPORTED_CODES:
      # A subclass that inherits its code (SIESourceVoucherTakenError) is not counted.
      owners = sum(1 for c in classes if c.__dict__.get("code") == name)
      assert owners == (0 if name in NOT_A_CLASS_CODE else 1), name
