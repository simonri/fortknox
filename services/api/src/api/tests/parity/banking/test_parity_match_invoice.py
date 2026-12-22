"""banking.api.02's customer-invoice match routes against Accounted (fixtures from
docs/port/tools/parity/record_banking_match_invoice.py, oracle banking_match_invoice_oracle.ts: the route bodies' own
statements past their reads):

- GET /transactions/{id}/match-invoice/preview past its reads (preview_payment, preview_body), at f55bc8614: fx_conversion
  and its paid_in_invoice_currency, is_fully_paid, the overshoot, overpayment (crm#1045), fee (crm#1364) and cash-partial
  refusals, entry_type, the lines over a sale booked first or what 1510 carries, compared as the JSON the client reads;
- the POST's FX conversion (_tx_abs_sek, paid_in_invoice_currency) and its custom-lines balance check.

The line builders reach invoicing's still-stubbed helpers; those run as their TS bodies (invoice_fakes) until the
owner lands.
"""

import json
from decimal import Decimal
from typing import Any

import pytest
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.transactions.invoice_match_endpoints import _json, _tx_abs_sek, custom_lines_unbalanced, paid_in_invoice_currency, preview_body, preview_payment


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)


def _wire(value: Any) -> Any:
  """What the route's JSONResponse puts on the wire, read back as the parity fixtures are (numbers as Decimal)."""
  return json.loads(_json(value).body, parse_float=Decimal)


def preview(
  transaction: dict[str, Any],
  invoice: dict[str, Any],
  accounting_method: str,
  entity_type: str,
  payment_account: str,
  rate_info: Any,
  overpayment_account: str | None,
  fee_account: str | None,
  sale_plan: dict[str, Any],
  carried_sek: Any,
) -> Any:
  payment = preview_payment(transaction, invoice, accounting_method, rate_info, overpayment_account, fee_account)
  if isinstance(payment, dict):
    return _wire(payment)
  carried = sale_plan["receivableSek"] if sale_plan["required"] else carried_sek
  body = preview_body(transaction, invoice, accounting_method, entity_type, payment_account, payment, sale_plan.get("entry"), carried)
  return _wire({"body": body})


def post_fx(transaction: dict[str, Any], rate: Any) -> Any:
  tx_abs_sek = _tx_abs_sek(transaction)
  return _wire({"txAbsSek": tx_abs_sek, "paidInInvoiceCurrency": paid_in_invoice_currency(tx_abs_sek, rate)})


def custom_lines_check(lines: list[dict[str, Any]]) -> Any:
  return _wire(custom_lines_unbalanced(lines))


def test_preview_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(preview, parity_fixture("banking/match_invoice_preview.expected.json.gz"))


def test_post_fx_conversion_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(post_fx, parity_fixture("banking/match_invoice_post_fx.expected.json.gz"))


def test_custom_lines_balance_check_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(custom_lines_check, parity_fixture("banking/match_invoice_custom_lines.expected.json.gz"))
