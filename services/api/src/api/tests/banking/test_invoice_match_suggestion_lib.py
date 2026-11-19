"""Port of src/lib/transactions/__tests__/invoice-match-suggestion.test.ts (5 cases, 7 rows): find_invoice_match_suggestion
(api.transactions.invoice_match_suggestion, ported early by banking.api.01), the gates and the returned code +
candidate shape. The TS's table mock (`setTable('suppliers' | 'supplier_invoices' | 'customers' | 'invoices')`) is
rows of the company; the invoicing helpers the intercept reaches are owner stubs, faked with their TS behavior while
they are (categorize_fakes.install_invoicing_fakes). "Queries nothing" reads the statements the session sent."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import insert_row, install_invoicing_fakes
from api.tests.banking.ingest_world import statements
from api.transactions.invoice_match_suggestion import find_invoice_match_suggestion
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Log:
  def __init__(self) -> None:
    self.warnings: list[tuple[str, dict[str, Any]]] = []

  def info(self, *_a: Any, **_k: Any) -> None: ...

  def error(self, *_a: Any, **_k: Any) -> None: ...

  def warning(self, message: str, **context: Any) -> None:
    self.warnings.append((message, context))

  def child(self, **_k: Any) -> "Log":
    return self


SUPPLIER_PAYMENT = {
  "date": "2026-05-12",
  "amount": -1250,
  "currency": "SEK",
  "amount_sek": None,
  "exchange_rate": None,
  "merchant_name": "Kontorsbolaget",
  "description": "Kontorsbolaget",
}


@pytest.fixture(autouse=True)
def _invoicing(monkeypatch: pytest.MonkeyPatch) -> None:
  install_invoicing_fakes(monkeypatch)


async def _open_supplier_invoice(session: AsyncSession, company: UUID, user: User, remaining: float = 1250) -> UUID:
  supplier = await insert_row(session, "suppliers", user_id=user.id, company_id=company, name="Kontorsbolaget AB")
  return await insert_row(
    session,
    "supplier_invoices",
    user_id=user.id,
    company_id=company,
    supplier_id=supplier,
    arrival_number=1,
    supplier_invoice_number="F-100",
    invoice_date=date(2026, 4, 30),
    due_date=date(2026, 5, 30),
    status="registered",
    remaining_amount=remaining,
    total=remaining,
    currency="SEK",
    total_sek=remaining,
  )


async def test_returns_tx_categorize_suggest_si_match_with_the_open_supplier_invoice_for_a_plain_244x_payment(
  session: AsyncSession, company: UUID, user: User
) -> None:
  si = await _open_supplier_invoice(session, company, user)
  suggestion = await find_invoice_match_suggestion(
    session, company, {"transaction": SUPPLIER_PAYMENT, "debitAccount": "2440", "creditAccount": "1930", "isBusiness": True}, Log()
  )
  assert suggestion == {
    "code": "TX_CATEGORIZE_SUGGEST_SI_MATCH",
    "details": {
      "candidates": [
        {
          "supplier_invoice_id": str(si),
          "invoice_number": "F-100",
          "invoice_date": "2026-04-30",
          "remaining_amount": 1250,
          "currency": "SEK",
          "supplier_name": "Kontorsbolaget AB",
        }
      ]
    },
  }


async def test_returns_null_and_queries_nothing_when_confirm_no_match_overrides_the_intercept(session: AsyncSession, company: UUID, user: User) -> None:
  await _open_supplier_invoice(session, company, user)
  log = Log()
  async with statements(session) as seen:
    suggestion = await find_invoice_match_suggestion(
      session,
      company,
      {"transaction": SUPPLIER_PAYMENT, "debitAccount": "2440", "creditAccount": "1930", "isBusiness": True, "confirmNoMatch": True},
      log,
    )
  assert suggestion is None
  assert seen == []
  assert any(message == "supplier-invoice match suggestion bypassed" for message, _ in log.warnings)


@pytest.mark.parametrize(
  "mapping",
  [
    {"debitAccount": "6110", "creditAccount": "1930", "isBusiness": True},
    {"debitAccount": "2440", "creditAccount": "2893", "isBusiness": True},
    {"debitAccount": "2440", "creditAccount": "1930", "isBusiness": False},
  ],
  ids=["an ordinary expense account", "a 244x debit against a non-cash credit", "a private marking"],
)
async def test_does_not_intercept(session: AsyncSession, company: UUID, user: User, mapping: dict[str, Any]) -> None:
  await _open_supplier_invoice(session, company, user)
  async with statements(session) as seen:
    suggestion = await find_invoice_match_suggestion(session, company, {"transaction": SUPPLIER_PAYMENT, **mapping}, Log())
  assert suggestion is None
  assert seen == []


async def test_returns_null_when_no_open_supplier_invoice_matches_the_amount(session: AsyncSession, company: UUID, user: User) -> None:
  await _open_supplier_invoice(session, company, user, remaining=9000)
  suggestion = await find_invoice_match_suggestion(
    session, company, {"transaction": SUPPLIER_PAYMENT, "debitAccount": "2440", "creditAccount": "1930", "isBusiness": True}, Log()
  )
  assert suggestion is None


async def test_returns_tx_categorize_suggest_ci_match_for_a_plain_151x_receipt_an_unpaid_customer_invoice_covers(
  session: AsyncSession, company: UUID, user: User
) -> None:
  customer = await insert_row(session, "customers", user_id=user.id, company_id=company, name="Kund AB")
  inv = await insert_row(
    session,
    "invoices",
    user_id=user.id,
    company_id=company,
    customer_id=customer,
    invoice_number="1001",
    invoice_date=date(2026, 4, 12),
    due_date=date(2026, 5, 12),
    status="sent",
    remaining_amount=5000,
    total=5000,
    currency="SEK",
    total_sek=5000,
  )
  suggestion = await find_invoice_match_suggestion(
    session,
    company,
    {
      "transaction": {**SUPPLIER_PAYMENT, "amount": 5000, "merchant_name": "Kund AB", "description": "Kund AB"},
      "debitAccount": "1930",
      "creditAccount": "1510",
      "isBusiness": True,
    },
    Log(),
  )
  assert suggestion == {
    "code": "TX_CATEGORIZE_SUGGEST_CI_MATCH",
    "details": {
      "candidates": [
        {
          "invoice_id": str(inv),
          "invoice_number": "1001",
          "invoice_date": "2026-04-12",
          "remaining_amount": 5000,
          "currency": "SEK",
          "customer_name": "Kund AB",
          "match_reason": "name_amount_fuzzy",
        }
      ]
    },
  }
