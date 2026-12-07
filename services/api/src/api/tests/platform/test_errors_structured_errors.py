"""Port of src/lib/errors/__tests__/structured-errors.test.ts: the registry, and error_response's envelope.

The typed bookkeeping errors (lib/bookkeeping/errors.ts) are bookkeeping's to port: the cases that construct one wait
for those stubs (needs_stub)."""

import json
from typing import Annotated, Any

import pytest
import structlog
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import error_with
from api.common.structured_errors import get_error_entry, list_error_codes
from api.common.zod import ZodModel, ZString, min_len, parse
from api.tests.platform.errors_at_pin import at_pin

LOG = structlog.get_logger()


def envelope(res: Any) -> dict[str, Any]:
  return json.loads(res.body)


def entry(code: str) -> Any:
  found = get_error_entry(code)
  assert found is not None, f"missing entry for {code}"
  return found


class TestRegistry:
  def test_has_entries_for_the_canonical_generic_codes(self) -> None:
    for code in ("INTERNAL_ERROR", "VALIDATION_ERROR", "UNAUTHORIZED", "FORBIDDEN", "NOT_FOUND", "CONFLICT", "RATE_LIMITED", "COMPANY_CONTEXT_MISSING"):
      found = entry(code)
      assert found.message_sv
      assert found.message_en

  def test_has_422_entries_for_the_bjorn_lunden_connect_verdicts(self) -> None:
    for code in ("BL_INTEGRATION_NOT_ACTIVATED", "BL_COMPANY_KEY_NOT_FOUND"):
      found = entry(code)
      # 422, never 401: the caller's own session is fine and a 401 can trip client-side auth interceptors.
      assert found.http_status == 422
      assert found.message_sv
      assert found.message_en

  def test_registers_bokio_plan_no_api_as_a_422_that_names_the_plans_and_never_blames_the_token(self) -> None:
    found = entry("BOKIO_PLAN_NO_API")
    assert found.http_status == 422
    assert "Plus, Premium och Business" in found.message_sv
    assert "Basic" in found.message_sv
    assert "kontrollera integrationsuppgifterna" not in found.message_sv.lower()
    assert "Plus, Premium and Business" in found.message_en
    assert not found.retryable

  def test_has_an_entry_for_every_code_the_link_transaction_service_can_emit(self) -> None:
    for code in (
      "LINK_TX_JE_NOT_FOUND",
      "LINK_TX_JE_NOT_POSTED",
      "LINK_TX_TX_ALREADY_LINKED",
      "LINK_TX_INVOICE_NOT_FOUND",
      "LINK_TX_INVOICE_NOT_OPEN",
      "LINK_TX_INVOICE_CREDIT_NOTE",
      "LINK_TX_INVOICE_RACE",
      "LINK_TX_INVOICE_CURRENCY_MISMATCH",
      "LINK_TX_DB_ERROR",
    ):
      found = entry(code)
      assert found.message_sv
      assert found.message_en

  def test_registers_personnummer_encryption_not_configured_as_a_503_configuration_gap(self) -> None:
    found = entry("PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED")
    assert found.http_status == 503
    assert "PERSONNUMMER_ENCRYPTION_KEY" in found.message_sv
    assert "Kontakta supporten" in found.message_sv
    assert "PERSONNUMMER_ENCRYPTION_KEY" in found.message_en
    assert "PERSONNUMMER_ENCRYPTION_KEY" in found.remediation["description"]
    # Retrying without the variable fails identically: never transient.
    assert not found.retryable

  @at_pin("PROVIDER_RESOURCE_FORBIDDEN's copy at the pin (crm#1014)")
  def test_registers_provider_resource_forbidden_as_a_403_that_sends_the_user_to_another_fortnox_user_not_to_a_bare_reconnect(self) -> None:
    import re

    # The provider refused one register on a grant that keeps working, so a bare "Återanslut" is the one thing this
    # message must not say: reconnecting as the same user re-mints the same grant and meets the same refusal. Fortnox
    # reads with the rights of the user who connected, so the way out is a user who has the right (crm#1014).
    found = entry("PROVIDER_RESOURCE_FORBIDDEN")
    assert found.http_status == 403
    assert re.search(r"återansluta med samma användare hjälper inte", found.message_sv, re.I)
    assert not re.search(r"återanslut för att fortsätta", found.message_sv, re.I)
    assert re.search(r"användaren som kopplade Fortnox", found.message_sv)
    assert re.search(r"redovisningsbyrå", found.message_sv)
    assert re.search(r"same user will not help", found.message_en)
    # Retrying the same call hits the same permission gap: not transient.
    assert not found.retryable

  def test_list_error_codes_returns_at_least_the_bookkeeping_generic_and_provider_codes(self) -> None:
    codes = list_error_codes()
    assert len(codes) > 20
    for code in (
      "JOURNAL_ENTRY_NOT_BALANCED",
      "PROVIDER_AUTH_EXPIRED",
      "BOKIO_COMPANY_NOT_FOUND",
      "CANNOT_EDIT_NON_DRAFT",
      "MANDATORY_DIMENSION_MISSING",
      "ECONNREFUSED",
    ):
      assert code in codes
    # Node network system codes registered as retryable transients (#337).
    assert entry("ECONNREFUSED").retryable is True

  @at_pin("BANK_ANCHOR_REFUSED in the registry")
  def test_registers_the_reconciliation_link_refusal_bank_anchor_refused_as_a_non_retryable_conflict_with_a_swedish_message(self) -> None:
    found = get_error_entry("BANK_ANCHOR_REFUSED")
    assert found is not None
    assert found.http_status == 409
    assert not found.retryable
    assert found.message_sv.startswith("Kopplingen nekades")


def _bookkeeping_database_error(cause: str, pg_code: str | None = None) -> Any:
  from api.bookkeeping.service import BookkeepingDatabaseError

  return BookkeepingDatabaseError("commit_entry", cause, pg_code)


class TestErrorResponse:
  @pytest.mark.parametrize(
    ("err", "code"),
    [
      pytest.param(lambda: {"code": "PT409", "message": "BANK_ANCHOR_SETTLEMENT_CHANGED"}, "BANK_ANCHOR_SETTLEMENT_CHANGED", id="raw"),
      pytest.param(
        lambda: _bookkeeping_database_error("BANK_BOOKING_SOURCE_CHANGED", "PT409"),
        "BANK_BOOKING_SOURCE_CHANGED",
        id="bookkeeping",
      ),
    ],
  )
  def test_answers_a_named_bank_refusal_with_its_own_code_and_swedish_message(self, err: Any, code: str) -> None:
    response = error_response(err(), LOG)
    assert response.status_code == 409
    error = envelope(response)["error"]
    assert (error["code"], error["message"], error["details"]["pgCode"]) == (code, entry(code).message_sv, "PT409")

  @pytest.mark.parametrize(
    "err",
    [
      pytest.param(lambda: {"code": "PT409", "message": "SOME_UNREGISTERED_REFUSAL"}, id="raw"),
      pytest.param(
        lambda: _bookkeeping_database_error("SOME_UNREGISTERED_REFUSAL", "PT409"),
        id="bookkeeping",
      ),
    ],
  )
  def test_keeps_the_generic_conflict_for_an_unregistered_refusal_without_exposing_its_database_message(self, err: Any) -> None:
    response = error_response(err(), LOG)
    assert response.status_code == 409
    error = envelope(response)["error"]
    assert (error["code"], error["message"], error["details"]["pgCode"]) == ("CONFLICT", "En konflikt uppstod. Ladda om sidan och försök igen.", "PT409")

  @pytest.mark.needs_stub("api.bookkeeping.service.bookkeeping_error_response")
  def test_keeps_the_legacy_bookkeeping_response_status_consistent_with_a_bank_conflict(self) -> None:
    from api.bookkeeping.service import bookkeeping_error_response

    assert bookkeeping_error_response(_bookkeeping_database_error("changed", "PT409")).status_code == 409
    assert bookkeeping_error_response(_bookkeeping_database_error("BANK_BOOKING_SETTLEMENT_CHANGED", "PT409")).status_code == 409
    assert bookkeeping_error_response(_bookkeeping_database_error("unrelated", "XX000")).status_code == 500

  def test_maps_a_plain_error_carrying_a_registry_code_to_that_code_status_and_request_id(self) -> None:
    # The shape the personnummer encryption raises when the key is unset in production.
    err = error_with("PERSONNUMMER_ENCRYPTION_KEY is required in production", code="PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED")
    res = error_response(err, LOG, request_id="req_1996")
    assert res.status_code == 503
    assert res.headers["X-Request-Id"] == "req_1996"
    error = envelope(res)["error"]
    assert error["code"] == "PERSONNUMMER_ENCRYPTION_NOT_CONFIGURED"
    assert "PERSONNUMMER_ENCRYPTION_KEY" in error["message"]
    assert error["requestId"] == "req_1996"
    # The raw English message must not replace the registry message.
    assert error["message"] != str(err)

  def test_maps_bookkeeping_error_to_its_code_structured_details_and_swedish_message(self) -> None:
    from api.bookkeeping.service import JournalEntryNotBalancedError

    res = error_response(JournalEntryNotBalancedError(100, 90), LOG, request_id="req_1")
    assert res.status_code == 400
    assert res.headers["X-Request-Id"] == "req_1"
    error = envelope(res)["error"]
    assert error["code"] == "JOURNAL_ENTRY_NOT_BALANCED"
    assert "balanserar inte" in error["message"].lower()
    assert error["requestId"] == "req_1"
    assert error["details"]["totalDebit"] == 100
    assert error["details"]["totalCredit"] == 90

  def test_maps_a_required_dimension_refusal_to_mandatory_dimension_missing_not_a_500(self) -> None:
    from api.dimensions.service import MandatoryDimensionMissingError

    err = MandatoryDimensionMissingError([{"account_number": "7510", "sie_dim_no": "6", "dimension_name": "Projekt"}])
    res = error_response(err, LOG, request_id="req_dim")
    assert res.status_code == 400
    error = envelope(res)["error"]
    assert error["code"] == "MANDATORY_DIMENSION_MISSING"
    assert error["details"] == {"violations": [{"account_number": "7510", "sie_dim_no": "6", "dimension_name": "Projekt"}]}

  def test_preserves_accounts_not_in_chart_error_details(self) -> None:
    from api.bookkeeping.service import AccountsNotInChartError

    error = envelope(error_response(AccountsNotInChartError(["1930", "2641"]), LOG, request_id="req_2"))["error"]
    assert error["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert error["details"]["account_numbers"] == ["1930", "2641"]

  def test_an_unset_typed_error_field_drops_out_of_details_as_undefined_does_in_json(self) -> None:
    """Fortknox regression, not a TS case: `{ debitAccount: err.debitAccount, creditAccount: err.creditAccount }` with
    creditAccount undefined serializes without the key, while an explicit null stays null. The stub class cannot be
    constructed, so the instance is made without __init__, as bookkeeping's port will leave an unset field."""
    from api.bookkeeping.service import InvalidMappingResultError

    err = Exception.__new__(InvalidMappingResultError)
    err.debitAccount = "1930"  # type: ignore[attr-defined]
    error = envelope(error_response(err, LOG))["error"]
    assert error["code"] == "INVALID_MAPPING_RESULT"
    assert error["details"] == {"debitAccount": "1930"}

    err.creditAccount = None  # type: ignore[attr-defined]
    assert envelope(error_response(err, LOG))["error"]["details"] == {"debitAccount": "1930", "creditAccount": None}

  def test_maps_zod_error_to_validation_error_with_field_issues(self) -> None:
    class Body(ZodModel):
      name: Annotated[ZString, min_len(1)]

    with pytest.raises(Exception) as raised:
      parse(Body, {"name": ""})
    res = error_response(raised.value, LOG, request_id="req_3")
    assert res.status_code == 400
    error = envelope(res)["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert any(issue["field"] == "name" for issue in error["details"]["issues"])

  def test_maps_postgres_unique_violation_to_validation_error_with_pg_code(self) -> None:
    res = error_response(error_with("duplicate key", code="23505"), LOG, request_id="req_4")
    assert res.status_code == 400
    error = envelope(res)["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"]["pgCode"] == "23505"

  def test_maps_the_ignored_transaction_journal_constraint_to_a_typed_conflict(self) -> None:
    pg_err = error_with('new row for relation "transactions" violates check constraint "transactions_is_ignored_no_journal_entry"', code="23514")
    res = error_response(pg_err, LOG, request_id="req_ignored_tx")
    assert res.status_code == 409
    error = envelope(res)["error"]
    assert error["code"] == "TX_CATEGORIZE_IGNORED_CONFLICT"
    assert "check constraint" not in error["message"]
    assert error["details"]["pgCode"] == "23514"

  def test_does_not_apply_unrelated_message_heuristics_to_postgres_errors(self) -> None:
    res = error_response(error_with("Invoice not found", code="P0001"), LOG, request_id="req_pg_unrelated")
    assert res.status_code == 500
    assert envelope(res)["error"]["code"] == "INTERNAL_ERROR"

  def test_maps_postgres_no_data_found_to_not_found_with_pg_code(self) -> None:
    res = error_response(error_with("invoice not found", code="P0002"), LOG, request_id="req_pg_not_found")
    assert res.status_code == 404
    error = envelope(res)["error"]
    assert error["code"] == "NOT_FOUND"
    assert error["details"]["pgCode"] == "P0002"

  def test_falls_back_to_internal_error_for_unknown_shapes(self) -> None:
    res = error_response(Exception("boom"), LOG, request_id="req_5")
    assert res.status_code == 500
    error = envelope(res)["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["requestId"] == "req_5"

  def test_passes_through_entries_with_remediation_hints(self) -> None:
    res = error_response_from_code("PROVIDER_AUTH_EXPIRED", LOG, request_id="req_6")
    assert envelope(res)["error"]["code"] == "PROVIDER_AUTH_EXPIRED"
    assert res.status_code == 401

  def test_error_response_from_code_emits_request_id_in_header(self) -> None:
    assert error_response_from_code("NOT_FOUND", LOG, request_id="req_7").headers["X-Request-Id"] == "req_7"

  def test_preserves_entry_date_outside_fiscal_period_error_fields(self) -> None:
    from api.bookkeeping.service import EntryDateOutsideFiscalPeriodError

    err = EntryDateOutsideFiscalPeriodError("2026-01-01", "FY2025", "2025-01-01", "2025-12-31")
    error = envelope(error_response(err, LOG, request_id="req_8"))["error"]
    assert error["code"] == "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
    assert error["details"] == {"entryDate": "2026-01-01", "periodName": "FY2025", "periodStart": "2025-01-01", "periodEnd": "2025-12-31"}


class TestRegressionExplicitNullDetails:
  def test_an_explicit_null_reaches_the_body_and_an_omitted_one_does_not(self) -> None:
    # buildResponse spreads details whenever it is `!== undefined`.
    assert envelope(error_response(Exception("boom"), LOG, details=None))["error"]["details"] is None
    assert "details" not in envelope(error_response(Exception("boom"), LOG))["error"]
    assert envelope(error_response_from_code("NOT_FOUND", LOG, details=None))["error"]["details"] is None
    assert "details" not in envelope(error_response_from_code("NOT_FOUND", LOG))["error"]


def _contract_instance(cls: type[Exception], message: str, **fields: Any) -> Exception:
  """An instance of a bookkeeping/dimension stub class built without its (stub) __init__, carrying the fields the TS
  constructor sets (name, message, the camelCase fields, and code where the constructor computes it). It runs the
  platform's error_response dispatch on the contract the stub docstrings fix; the needs_stub cases above still run
  the owner's real constructor in wave 7."""
  err = Exception.__new__(cls)
  Exception.__init__(err, message)
  err.name = cls.__name__  # type: ignore[attr-defined]
  for key, value in fields.items():
    setattr(err, key, value)
  return err


def _bookkeeping_database_error_contract(cause: str, pg_code: str | None = None) -> Exception:
  from api.bookkeeping.service import BookkeepingDatabaseError
  from api.common.structured_errors import conflict_code

  return _contract_instance(
    BookkeepingDatabaseError,
    f'Database operation "commit_entry" failed: {cause}',
    operation="commit_entry",
    cause=cause,
    pgCode=pg_code,
    # The TS constructor: `this.code = pgCode === 'PT409' ? conflictCode(cause) : BOOKKEEPING_DATABASE_ERROR`.
    code=conflict_code(cause) if pg_code == "PT409" else "BOOKKEEPING_DATABASE_ERROR",
  )


class TestErrorResponseTypedErrorContract:
  """The 6 typed-error cases of the TS file whose needs_stub originals above wait for the bookkeeping/ledger classes,
  run now against contract-shaped instances (same inputs, same expected envelopes). bookkeepingErrorResponse is a
  plain stub function and has no counterpart here."""

  def test_answers_a_named_bank_refusal_with_its_own_code_and_swedish_message(self) -> None:
    code = "BANK_BOOKING_SOURCE_CHANGED"
    response = error_response(_bookkeeping_database_error_contract(code, "PT409"), LOG)
    assert response.status_code == 409
    error = envelope(response)["error"]
    assert (error["code"], error["message"], error["details"]["pgCode"]) == (code, entry(code).message_sv, "PT409")

  def test_keeps_the_generic_conflict_for_an_unregistered_refusal_without_exposing_its_database_message(self) -> None:
    response = error_response(_bookkeeping_database_error_contract("SOME_UNREGISTERED_REFUSAL", "PT409"), LOG)
    assert response.status_code == 409
    error = envelope(response)["error"]
    assert (error["code"], error["message"], error["details"]["pgCode"]) == ("CONFLICT", "En konflikt uppstod. Ladda om sidan och försök igen.", "PT409")

  def test_maps_bookkeeping_error_to_its_code_structured_details_and_swedish_message(self) -> None:
    from api.bookkeeping.service import JournalEntryNotBalancedError

    err = _contract_instance(
      JournalEntryNotBalancedError, "Journal entry is not balanced: debits (100) != credits (90)", totalDebit=100, totalCredit=90, kind="draft"
    )
    res = error_response(err, LOG, request_id="req_1")
    assert res.status_code == 400
    assert res.headers["X-Request-Id"] == "req_1"
    error = envelope(res)["error"]
    assert error["code"] == "JOURNAL_ENTRY_NOT_BALANCED"
    assert "balanserar inte" in error["message"].lower()
    assert error["requestId"] == "req_1"
    assert error["details"]["totalDebit"] == 100
    assert error["details"]["totalCredit"] == 90

  def test_maps_a_required_dimension_refusal_to_mandatory_dimension_missing_not_a_500(self) -> None:
    from api.dimensions.service import MandatoryDimensionMissingError

    violations = [{"account_number": "7510", "sie_dim_no": "6", "dimension_name": "Projekt"}]
    err = _contract_instance(MandatoryDimensionMissingError, "Konto 7510 kräver dimensionen Projekt.", violations=violations)
    res = error_response(err, LOG, request_id="req_dim")
    assert res.status_code == 400
    error = envelope(res)["error"]
    assert error["code"] == "MANDATORY_DIMENSION_MISSING"
    assert error["details"] == {"violations": [{"account_number": "7510", "sie_dim_no": "6", "dimension_name": "Projekt"}]}

  def test_preserves_accounts_not_in_chart_error_details(self) -> None:
    from api.bookkeeping.service import AccountsNotInChartError

    err = _contract_instance(AccountsNotInChartError, "Accounts not enabled in chart of accounts: 1930, 2641", accountNumbers=["1930", "2641"])
    error = envelope(error_response(err, LOG, request_id="req_2"))["error"]
    assert error["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert error["details"]["account_numbers"] == ["1930", "2641"]

  def test_preserves_entry_date_outside_fiscal_period_error_fields(self) -> None:
    from api.bookkeeping.service import EntryDateOutsideFiscalPeriodError

    err = _contract_instance(
      EntryDateOutsideFiscalPeriodError,
      'Entry date 2026-01-01 is outside fiscal period "FY2025" (2025-01-01 - 2025-12-31)',
      entryDate="2026-01-01",
      periodName="FY2025",
      periodStart="2025-01-01",
      periodEnd="2025-12-31",
    )
    error = envelope(error_response(err, LOG, request_id="req_8"))["error"]
    assert error["code"] == "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"
    assert error["details"] == {"entryDate": "2026-01-01", "periodName": "FY2025", "periodStart": "2025-01-01", "periodEnd": "2025-12-31"}


class TestRegressionPrototypeKeys:
  # Not the TS behavior, approved by RULINGS 2026-11-15 ruling 5 (a narrow exception to PLAN §1 decision 1; FOLLOWUPS,
  # DECISIONS 2026-11-15): the TS's `code in REGISTRY` on a plain object answers Object.prototype keys; the dict
  # lookup does not.
  @pytest.mark.parametrize("code", ["toString", "constructor", "__proto__", "hasOwnProperty", "valueOf"])
  def test_object_prototype_keys_are_not_registered_codes(self, code: str) -> None:
    from api.common.structured_errors import has_error_entry

    assert code not in list_error_codes()
    assert has_error_entry(code) is False
    assert get_error_entry(code) is None
