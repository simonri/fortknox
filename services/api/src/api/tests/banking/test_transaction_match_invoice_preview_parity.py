"""Port of src/app/api/transactions/[id]/match-invoice/__tests__/preview-parity.test.ts (6): the bank-match preview
is the booking.

For one transaction and invoice, GET /transactions/{id}/match-invoice/preview returns exactly the rows POST
/transactions/{id}/match-invoice hands createJournalEntry: texts, amounts and dimension bags. Both routes run for
real on one fixture; as in the TS, only the engine's writes (findFiscalPeriod, createJournalEntry, reverseEntry)
and the side effects (match log, duplicate detection, suggestion clearing, payment row, chart check, events) are
replaced. The mocked createJournalEntry answers a real posted verifikat so the transaction link holds.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.accounts import account_validation
from api.bookkeeping import engine
from api.currency import riksbanken
from api.invoices import service as invoices
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.match_fakes import Recorder, insert_customer, insert_invoice, insert_items, recorder
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]


@pytest.fixture
def booked(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User, recorder: Recorder) -> list[dict[str, Any]]:
  """The inputs createJournalEntry was called with."""
  fake_invoice_owner_stubs(monkeypatch)
  calls: list[dict[str, Any]] = []

  async def none(*_args: Any, **_kwargs: Any) -> Any:
    return None

  async def no_accounts(*_args: Any) -> list[str]:
    return []

  async def payment_row(*_args: Any) -> dict[str, Any]:
    return {"ok": True, "id": "ip-1"}

  async def period(*_args: Any) -> str:
    return "fp-1"

  async def create(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
    calls.append(input_)
    lines = [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in input_["lines"]]
    return {"id": str(await posted_entry(session, company, user, lines))}

  monkeypatch.setattr(invoices, "detect_duplicate_payment_voucher", none)
  monkeypatch.setattr(invoices, "record_invoice_payment_row", payment_row)
  monkeypatch.setattr(account_validation, "find_unresolvable_accounts", no_accounts)
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", none)
  monkeypatch.setattr(engine, "find_fiscal_period", period)
  monkeypatch.setattr(engine, "create_journal_entry", create)
  monkeypatch.setattr(engine, "reverse_entry", none)
  return calls


def as_preview_rows(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  rows = []
  for line in lines:
    row = {
      "account_number": line["account_number"],
      "debit_amount": float(line["debit_amount"]),
      "credit_amount": float(line["credit_amount"]),
      "description": line.get("line_description") if line.get("line_description") is not None else "",
    }
    if line.get("dimensions"):
      row["dimensions"] = line["dimensions"]
    rows.append(row)
  return rows


async def fixture(
  session: AsyncSession, company: UUID, user: User, *, amount: Any, method: str, items: list[dict[str, Any]], journal_entry_id: Any = None, **invoice: Any
) -> tuple[UUID, UUID]:
  async with replica(session):
    t = await insert_transaction(session, company, user.id, amount=amount, tx_date=date(2026, 5, 18))
  customer = await insert_customer(session, company, user.id, name="Kund AB")
  if "default_dimensions" in invoice:
    invoice["default_dimensions"] = json.dumps(invoice["default_dimensions"])
  inv = await insert_invoice(session, company, user.id, status="sent", paid_amount=0, customer_id=customer, journal_entry_id=journal_entry_id, **invoice)
  await insert_items(session, inv, [{**item, "dimensions": json.dumps(item.get("dimensions", {}))} for item in items])
  await set_settings(session, company, accounting_method=method, entity_type="aktiebolag")
  return t, inv


async def run(client: httpx.AsyncClient, t: UUID, inv: UUID, booked: list[dict[str, Any]]) -> tuple[Any, list[dict[str, Any]]]:
  shown = await client.get(f"/transactions/{t}/match-invoice/preview", params={"invoice_id": str(inv)})
  assert shown.status_code == 200, shown.text
  res = await client.post(f"/transactions/{t}/match-invoice", json={"invoice_id": str(inv)})
  assert res.status_code == 200, res.text
  return shown.json(), as_preview_rows(booked[0]["lines"]) if booked else []


class TestPreviewIsTheBooking:
  async def test_kontantmetod_the_cash_rows_per_item_bags_merged_over_the_invoice_bag(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
  ) -> None:
    t, inv = await fixture(
      session,
      company,
      user,
      amount=5000,
      method="cash",
      total=5000,
      subtotal=4000,
      vat_amount=1000,
      remaining_amount=5000,
      default_dimensions={"6": "P1"},
      items=[
        {"description": "Konsult", "vat_rate": 25, "line_total": 1000, "vat_amount": 250, "dimensions": {"1": "KS1"}},
        {"description": "Material", "vat_rate": 25, "line_total": 3000, "vat_amount": 750},
      ],
    )
    shown, rows = await run(client, t, inv, booked)
    assert shown["lines"] == rows
    assert len([line for line in shown["lines"] if (line.get("dimensions") or {}).get("1") == "KS1"]) == 1
    for line in shown["lines"]:
      assert line["dimensions"]["6"] == "P1"
    assert shown["document_dimensions"] == {"6": "P1"}

  async def test_kontantmetod_a_whole_krona_bank_row_books_1930_at_the_row_and_the_ore_on_3740(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
  ) -> None:
    t, inv = await fixture(
      session,
      company,
      user,
      amount=1235,
      method="cash",
      total=1234.56,
      subtotal=987.65,
      vat_amount=246.91,
      remaining_amount=1234.56,
      default_dimensions={"6": "P1"},
      items=[{"description": "Konsult", "vat_rate": 25, "line_total": 987.65, "vat_amount": 246.91}],
    )
    shown, rows = await run(client, t, inv, booked)
    assert shown["lines"] == rows
    assert [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in shown["lines"]] == [
      ["1930", 1235, 0],
      ["3001", 0, 987.65],
      ["2611", 0, 246.91],
      ["3740", 0, 0.44],
    ]
    for line in shown["lines"]:
      assert line["dimensions"] == {"6": "P1"}

  async def test_faktureringsmetod_the_clearing_rows_the_ore_residual_on_3740_every_leg_tagged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
  ) -> None:
    send = await posted_entry(session, company, user, [("1510", 12500.4, 0), ("3001", 0, 12500.4)])
    t, inv = await fixture(
      session,
      company,
      user,
      amount=12500,
      method="accrual",
      total=12500.4,
      remaining_amount=12500.4,
      journal_entry_id=send,
      default_dimensions={"6": "P1", "1": "KS1"},
      items=[],
    )
    shown, rows = await run(client, t, inv, booked)
    assert shown["lines"] == rows
    assert [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in shown["lines"]] == [
      ["1930", 12500, 0],
      ["1510", 0, 12500.4],
      ["3740", 0.4, 0],
    ]
    assert shown["lines"][0]["description"] == "Inbetalning kundfaktura F-2024001, Kund AB"
    for line in shown["lines"]:
      assert line["dimensions"] == {"6": "P1", "1": "KS1"}
    assert shown["document_dimensions"] == {"6": "P1", "1": "KS1"}

  async def test_an_untagged_invoice_previews_and_books_untagged_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
  ) -> None:
    send = await posted_entry(session, company, user, [("1510", 12500, 0), ("3001", 0, 12500)])
    t, inv = await fixture(session, company, user, amount=12500, method="accrual", total=12500, journal_entry_id=send, items=[])
    shown, rows = await run(client, t, inv, booked)
    assert shown["lines"] == rows
    for line in shown["lines"]:
      assert "dimensions" not in line
    # `document_dimensions` undefined: left out of the JSON.
    assert "document_dimensions" not in shown


MATCH_INVOICE_AT_PIN = behind_pin("files", "src/app/api/transactions/[id]/match-invoice/route.ts", "the overpayment account of a match (banking.delta.02)")


class TestACustomerWhoPaidAKronaOrMoreTooMuch:
  """crm#1045: a RUT invoice on kontantmetoden with 418,75 left to pay, settled by a 420,00 bank row."""

  async def overpaid(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
    return await fixture(
      session,
      company,
      user,
      amount=420,
      method="cash",
      total=837.5,
      subtotal=670,
      vat_amount=167.5,
      remaining_amount=418.75,
      items=[
        {
          "description": "Fönsterputs",
          "quantity": 1,
          "unit_price": 670,
          "vat_rate": 25,
          "line_total": 670,
          "vat_amount": 167.5,
          "deduction_type": "rut",
          "deduction_amount": 418.75,
          "work_type": "STAD",
        }
      ],
    )

  @MATCH_INVOICE_AT_PIN
  async def test_without_an_account_the_preview_books_nothing_and_names_the_excess_as_the_post_refuses(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
  ) -> None:
    t, inv = await self.overpaid(session, company, user)
    shown = await client.get(f"/transactions/{t}/match-invoice/preview", params={"invoice_id": str(inv)})
    res = await client.post(f"/transactions/{t}/match-invoice", json={"invoice_id": str(inv)})
    assert shown.status_code == 200, shown.text
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_AMOUNT_EXCEEDS_REMAINING"
    assert booked == []
    assert shown.json()["lines"] == []
    assert shown.json()["overpayment"] == {"excess": 1.25, "accounts": ["2420", "3740"], "account": None}

  @MATCH_INVOICE_AT_PIN
  async def test_with_3740_the_preview_is_the_booking_1930_at_the_bank_row_the_excess_on_3740(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
  ) -> None:
    t, inv = await self.overpaid(session, company, user)
    shown = await client.get(f"/transactions/{t}/match-invoice/preview", params={"invoice_id": str(inv), "overpayment_account": "3740"})
    assert shown.status_code == 200, shown.text
    res = await client.post(f"/transactions/{t}/match-invoice", json={"invoice_id": str(inv), "overpayment_account": "3740", "overpayment_amount": 1.25})
    assert res.status_code == 200, res.text
    assert shown.json()["overpayment"] == {"excess": 1.25, "accounts": ["2420", "3740"], "account": "3740"}
    assert shown.json()["lines"] == as_preview_rows(booked[0]["lines"])
    assert [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in shown.json()["lines"]] == [
      # Kontantmetoden: the customer's share only (ML 2023:200 7 kap. 16 §); the 418,75 kr ROT-avdrag (335 + 83,75
      # moms) waits for the payout.
      ["1930", 420, 0],
      ["3001", 0, 335],
      ["2611", 0, 83.75],
      ["3740", 0, 1.25],
    ]
