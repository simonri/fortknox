"""Port of src/lib/operations/__tests__/session-failure-response.test.ts: the dashboard's failure responders, pinned by what they answer,
status and body. The domain responders (customer, article, sales order) fold into session_failure_response."""

import json
from typing import Any

import structlog
from api.articles.commands import article_refusal_response
from api.common.errors import error_response
from api.customers.commands import customer_failure_response
from api.operations.session import session_failure_response
from api.operations.types import OperationOutcome
from api.sales_orders.result import ServiceResult, service_failure_response
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError

LOG = structlog.get_logger("test")
NO_REQUEST_ID: Any = None


class UniqueViolation(Exception):
  sqlstate = "23505"


DUPLICATE = IntegrityError("INSERT", None, UniqueViolation("duplicate key value"))

INVALID = "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
ALREADY_THERE = "En post med samma uppgifter finns redan."
MISSING = "Det gick inte att hitta. Det kan ha tagits bort: ladda om sidan."


def answer(response: Response) -> tuple[int, dict[str, Any]]:
  body = json.loads(bytes(response.body))
  assert set(body) == {"error"}
  return response.status_code, body["error"]


def refused(code: str, **about: Any) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, **about)


def body(code: str, message: str, message_en: str, *, request_id: str | None = "req-1", details: Any = None) -> dict[str, Any]:
  error: dict[str, Any] = {"code": code, "message": message, "message_en": message_en}
  if request_id is not None:
    error["requestId"] = request_id
  if details is not None:
    error["details"] = details
  return error


DATABASE_ERROR = (400, body("VALIDATION_ERROR", INVALID, "Validation error.", details={"pgCode": "23505"}))


class TestSessionFailureResponse:
  def test_answers_a_code_with_its_details_and_the_operations_swedish_message(self) -> None:
    sentence = "Ange minst ett fält att ändra."
    outcome = refused("VALIDATION_ERROR", message_sv=sentence, details={"field": "body"})
    assert answer(session_failure_response(outcome, LOG, "req-1")) == (
      400,
      body("VALIDATION_ERROR", sentence, "Validation error.", details={"field": "body"}),
    )

  def test_answers_a_failure_that_brings_its_english_and_its_next_step_with_all_three(self) -> None:
    remediation = {"description": "Unlock the year first.", "tool": "gnubok_list_fiscal_periods"}
    outcome = refused("PERIOD_LOCKED", message_sv="Året är låst.", message_en="The year is locked.", remediation=remediation)
    status, error = answer(session_failure_response(outcome, LOG, "req-1"))
    assert status == 400
    assert error == {**body("PERIOD_LOCKED", "Året är låst.", "The year is locked."), "remediation": remediation}

  def test_answers_a_database_error_as_the_database_error(self) -> None:
    assert answer(session_failure_response(refused("X_FAILED", error=DUPLICATE), LOG, "req-1")) == DATABASE_ERROR

  def test_an_english_sentence_alone_never_stands_beside_the_registrys_swedish(self) -> None:
    """Fortknox's own: the TS passes messageEn on only with messageSv."""
    _, error = answer(session_failure_response(refused("VALIDATION_ERROR", message_en="Alone."), LOG, "req-1"))
    assert error == body("VALIDATION_ERROR", INVALID, "Validation error.")


class TestCustomerFailureResponse:
  def test_carries_the_database_reason_of_a_failed_write_in_details_reason(self) -> None:
    assert answer(customer_failure_response(refused("CUSTOMER_UPDATE_FAILED", error=DUPLICATE), LOG, "req-1")) == (
      500,
      body("CUSTOMER_UPDATE_FAILED", "Kunden kunde inte uppdateras.", "Failed to update customer.", details={"reason": ALREADY_THERE}),
    )

  def test_answers_the_country_rule_in_its_own_swedish_and_english_text(self) -> None:
    texts = {"message_sv": "Landet stämmer inte.", "message_en": "The country does not match."}
    outcome = refused("CUSTOMER_COUNTRY_MISMATCH", message_sv="Landet stämmer inte.", details={"field": "country", "issue": "x", **texts})
    assert answer(customer_failure_response(outcome, LOG, "req-1")) == (
      400,
      body("CUSTOMER_COUNTRY_MISMATCH", "Landet stämmer inte.", "The country does not match.", details={"field": "country", "issue": "x"}),
    )

  def test_answers_any_other_refusal_as_its_registry_entry_with_the_details(self) -> None:
    empty = refused("VALIDATION_ERROR", message_sv="Ange minst ett fält att ändra.", details={"field": "body"})
    assert answer(customer_failure_response(empty, LOG, NO_REQUEST_ID)) == (
      400,
      body("VALIDATION_ERROR", INVALID, "Validation error.", request_id=None, details={"field": "body"}),
    )
    twice = refused("CUSTOMER_DUPLICATE_ORG_NUMBER", details={"field": "org_number"})
    assert answer(customer_failure_response(twice, LOG, "req-1")) == (
      409,
      body(
        "CUSTOMER_DUPLICATE_ORG_NUMBER",
        "En kund med samma organisationsnummer finns redan.",
        "A customer with that organisation number already exists.",
        details={"field": "org_number"},
      ),
    )


class TestArticleRefusalResponse:
  def test_keeps_the_activate_and_retry_envelope_for_accounts_outside_the_chart(self) -> None:
    outcome = refused("ACCOUNTS_NOT_IN_CHART", details={"account_numbers": ["3011"]})
    assert answer(article_refusal_response(outcome, LOG, "req-1")) == (
      400,
      {
        "code": "ACCOUNTS_NOT_IN_CHART",
        "message": "Följande konton behöver aktiveras: 3011",
        "account_numbers": ["3011"],
        "details": {"account_numbers": ["3011"]},
      },
    )

  def test_carries_the_database_reason_of_a_failed_write_in_details_reason(self) -> None:
    assert answer(article_refusal_response(refused("ARTICLE_CREATE_FAILED", error=DUPLICATE), LOG, "req-1")) == (
      500,
      body("ARTICLE_CREATE_FAILED", "Artikeln kunde inte skapas.", "Failed to create article.", details={"reason": ALREADY_THERE}),
    )

  def test_answers_any_other_refusal_as_its_registry_entry_with_the_details(self) -> None:
    assert answer(article_refusal_response(refused("NOT_FOUND", details={"id": "a-1"}), LOG, "req-1")) == (
      404,
      body("NOT_FOUND", MISSING, "Resource not found.", details={"id": "a-1"}),
    )


class TestServiceFailureResponse:
  def test_answers_a_missing_database_error_as_error_response_always_did(self) -> None:
    missing = answer(service_failure_response(ServiceResult(ok=False), LOG, "req-1"))
    assert missing == answer(error_response(None, LOG, request_id="req-1"))
    assert missing[1]["code"] == "INTERNAL_ERROR"

  def test_answers_a_database_error_as_the_database_error(self) -> None:
    assert answer(service_failure_response(ServiceResult(ok=False, db_error=DUPLICATE), LOG, "req-1")) == DATABASE_ERROR

  def test_answers_a_code_with_its_details(self) -> None:
    assert answer(service_failure_response(ServiceResult(ok=False, code="NOT_FOUND", details={"id": "o-1"}), LOG)) == (
      404,
      body("NOT_FOUND", MISSING, "Resource not found.", request_id=None, details={"id": "o-1"}),
    )
