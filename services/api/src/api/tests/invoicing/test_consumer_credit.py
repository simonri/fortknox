"""Port of src/lib/invoices/__tests__/consumer-credit.test.ts (9)."""

from typing import Any

import pytest
from api.invoices.consumer_credit import consumer_credit_applies, consumer_credit_refusal, consumer_invoice_terms, is_invoice_fee_line

LINE = {"description": "Målning av staket", "line_type": "product"}


def refusal(**overrides: Any) -> dict[str, Any] | None:
  base: dict[str, Any] = {
    "customer_type": "individual",
    "document_type": "invoice",
    "invoice_date": "2026-12-01",
    "due_date": "2026-12-31",
    "total": 1250,
    "items": [LINE],
  }
  return consumer_credit_refusal(**{**base, **overrides})


def test_reaches_private_persons_from_the_day_the_act_enters_into_force() -> None:
  assert consumer_credit_applies("individual", "2026-11-20") is True
  assert consumer_credit_applies("individual", "2026-11-19") is False
  assert consumer_credit_applies("swedish_business", "2026-12-01") is False
  assert consumer_credit_applies(None, "2026-12-01") is False


def test_holds_a_consumer_at_50_days_and_leaves_everyone_else_alone() -> None:
  assert consumer_invoice_terms(60, "individual", "2026-12-01") == 50
  assert consumer_invoice_terms(30, "individual", "2026-12-01") == 30
  assert consumer_invoice_terms(60, "individual", "2026-11-19") == 60
  assert consumer_invoice_terms(90, "swedish_business", "2026-12-01") == 90


@pytest.mark.parametrize("description", ["Fakturaavgift", "Faktureringsavgift 49 kr", "Aviavgift", "Invoice fee"])
def test_reads_a_fee_for_being_invoiced_by_its_text(description: str) -> None:
  assert is_invoice_fee_line({"description": description}) is True


@pytest.mark.parametrize("description", ["Påminnelseavgift", "Påminnelseavgift faktura 1042", "Dröjsmålsränta", "Frakt"])
def test_leaves_late_payment_costs_and_ordinary_lines_alone(description: str) -> None:
  assert is_invoice_fee_line({"description": description}) is False


def test_leaves_text_rows_alone() -> None:
  assert is_invoice_fee_line({"description": "Ingen fakturaavgift tas ut", "line_type": "text"}) is False


def test_lets_a_fee_free_invoice_due_within_50_days_through() -> None:
  assert refusal() is None
  assert refusal(due_date="2027-01-20") is None


def test_refuses_a_due_date_past_50_days_and_names_the_last_one_allowed() -> None:
  assert refusal(due_date="2027-01-21") == {
    "code": "INVOICE_CONSUMER_CREDIT_TERMS_TOO_LONG",
    "details": {"maxDays": 50, "countedFrom": "2026-12-01", "latestDueDate": "2027-01-20", "dueDate": "2027-01-21"},
  }


def test_counts_from_a_delivery_after_the_invoice_date_never_from_one_before_it() -> None:
  assert refusal(delivery_date="2026-12-20", due_date="2027-02-08") is None
  late = refusal(delivery_date="2026-12-20", due_date="2027-02-09")
  assert late is not None
  assert late["code"] == "INVOICE_CONSUMER_CREDIT_TERMS_TOO_LONG"
  assert refusal(delivery_date="2026-10-01", due_date="2027-01-20") is None


def test_refuses_an_invoice_fee_line() -> None:
  assert refusal(items=[LINE, {"description": "Fakturaavgift"}]) == {"code": "INVOICE_CONSUMER_CREDIT_FEE", "details": {"lines": ["Fakturaavgift"]}}


@pytest.mark.parametrize(
  "outside",
  [{"customer_type": "swedish_business"}, {"invoice_date": "2026-11-19"}, {"document_type": "quote"}, {"document_type": "proforma"}, {"total": -1250}],
)
def test_does_not_reach_businesses_earlier_invoices_other_documents_or_credit_notes(outside: dict[str, Any]) -> None:
  assert refusal(due_date="2027-06-01", items=[{"description": "Fakturaavgift"}], **outside) is None
