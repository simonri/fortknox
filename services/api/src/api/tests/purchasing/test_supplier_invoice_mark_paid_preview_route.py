"""Port of src/app/api/supplier-invoices/[id]/mark-paid/preview/__tests__/route.test.ts (16): GET
/supplier-invoices/{id}/mark-paid/preview.

The builders and the SEK resolver run for real against rows, so the cases pin what matters: what the dialog shows is
what mark-paid books (#2852, #2955). The TS mocked the engine's findFiscalPeriod and createJournalEntry to compare
the preview with what the generators would book; `booked` does the same here.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping import supplier_invoice_entries as entries
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.mark_paid_fakes import registration_voucher
from api.tests.purchasing.si_fakes import insert_si, insert_supplier, put
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BAG = {"6": "P1", "1": "KS1"}


@pytest.fixture
def booked(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The engine's two DB-touching functions, as the TS mocked them: the generators' input is recorded."""
  calls: list[dict[str, Any]] = []

  async def find_fiscal_period(*args: Any) -> str:
    return "period-1"

  async def create_journal_entry(session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.append(input_)
    return {"id": "entry-1", **input_}

  monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  return calls


def url(invoice_id: str, query: str = "amount=1234.56&payment_account=1930") -> str:
  return f"/supplier-invoices/{invoice_id}/mark-paid/preview?{query}"


ITEM = {
  "sort_order": 0,
  "description": "Kontorsmaterial",
  "quantity": 1,
  "unit": "st",
  "unit_price": Decimal("987.65"),
  "line_total": Decimal("987.65"),
  "account_number": "6110",
  "vat_rate": Decimal("0.25"),
  "vat_amount": Decimal("246.91"),
}


async def rounded_invoice(
  session: AsyncSession, company: UUID, user: User, *, supplier_name: str | None = "Leverantören AB", items: bool = True, **over: Any
) -> str:
  """roundedInvoice: 987.65 + 246.91 = 1 234.56 with öresavrundning, one 6110 line."""
  supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()), name=supplier_name or "")
  values: dict[str, Any] = {
    "subtotal": Decimal("987.65"),
    "vat_amount": Decimal("246.91"),
    "total": Decimal("1234.56"),
    "remaining_amount": Decimal("1234.56"),
    "ore_rounding": True,
    **over,
  }
  si = await insert_si(session, company, user.id, supplier_id=supplier, **values)
  if items:
    await put(session, "supplier_invoice_items", {"supplier_invoice_id": si, **ITEM})
  return si


async def method(session: AsyncSession, company: UUID, accounting_method: str) -> None:
  await set_settings(session, company, accounting_method=accounting_method)


def triples(lines: list[dict[str, Any]]) -> list[list[Any]]:
  return [[line["account_number"], line["debit_amount"], line["credit_amount"]] for line in lines]


def as_preview(line: dict[str, Any], *, with_dimensions: bool = False) -> dict[str, Any]:
  out = {
    "account_number": line["account_number"],
    "debit_amount": float(line["debit_amount"]),
    "credit_amount": float(line["credit_amount"]),
    "description": line.get("line_description") or "",
  }
  if with_dimensions and line.get("dimensions"):
    out["dimensions"] = line["dimensions"]
  return out


async def fetched_invoice(session: AsyncSession, invoice_id: str) -> dict[str, Any]:
  from api.bookkeeping.rows import pg_row
  from sqlalchemy import text

  row = (await session.execute(text("SELECT * FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).mappings().one()
  return pg_row(row)


async def items_of(session: AsyncSession, invoice_id: str) -> list[dict[str, Any]]:
  from api.bookkeeping.rows import pg_row
  from sqlalchemy import text

  return [
    pg_row(r) for r in (await session.execute(text("SELECT * FROM supplier_invoice_items WHERE supplier_invoice_id = :id"), {"id": invoice_id})).mappings()
  ]


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "GET", url("si-1"))).status_code == 401


async def test_returns_400_when_amount_is_missing_or_not_positive(client: httpx.AsyncClient, company: UUID) -> None:
  for query in ("payment_account=1930", "amount=0", "amount=abc"):
    res = await client.get(url("si-1", query))
    assert res.status_code == 400, query


async def test_returns_404_when_the_supplier_invoice_does_not_exist_in_the_company(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get(url(str(uuid4())))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_FOUND"


async def test_kontantmetod_and_oresavrundning_previews_the_whole_krona_payment_and_the_3740_residual(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(session, company, user)
  await method(session, company, "cash")
  res = await client.get(url(si))
  assert res.status_code == 200
  body = res.json()
  assert body["entry_type"] == "cash"
  # The expense on the item's own account at the ex-VAT line_total, the VAT added to it.
  assert triples(body["lines"]) == [["6110", 987.65, 0], ["2641", 246.91, 0], ["1930", 0, 1235], ["3740", 0.44, 0]]
  assert body["lines"][3]["description"] == "Öresavrundning"


async def test_kontantmetod_the_preview_is_line_for_line_what_create_supplier_invoice_cash_entry_books(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
) -> None:
  si = await rounded_invoice(session, company, user)
  await method(session, company, "cash")
  res = await client.get(url(si, "amount=1234.56&payment_account=1940"))
  body = res.json()
  # The same call the dashboard and v1 mark-paid routes make.
  await entries.create_supplier_invoice_cash_entry(
    session, company, user.id, await fetched_invoice(session, si), await items_of(session, si), "2026-09-21", "swedish_business", "Leverantören AB", "1940"
  )
  assert body["lines"] == [as_preview(line) for line in booked[0]["lines"]]


async def test_kontantmetod_without_oresavrundning_exact_ore_no_3740_line(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user, supplier_name=None, ore_rounding=None)
  await method(session, company, "cash")
  body = (await client.get(url(si))).json()
  assert next(line for line in body["lines"] if line["account_number"] == "1930")["credit_amount"] == 1234.56
  assert not any(line["account_number"] == "3740" for line in body["lines"])


async def test_kontantmetod_a_partial_amount_is_refused_as_the_post_refuses_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(session, company, user)
  await method(session, company, "cash")
  res = await client.get(url(si, "amount=500&payment_account=1930"))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"


async def test_faktureringsmetod_the_2440_clearing_preview_is_unchanged(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  await method(session, company, "accrual")
  body = (await client.get(url(si))).json()
  assert body["entry_type"] == "clearing"
  assert triples(body["lines"]) == [["2440", 1234.56, 0], ["1930", 0, 1234.56]]


# ── Dimensions travel with the lines


async def test_faktureringsmetod_the_clearing_preview_is_line_for_line_what_the_payment_entry_books_tags_included(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
) -> None:
  si = await rounded_invoice(
    session,
    company,
    user,
    registration_journal_entry_id=str(await posted_entry(session, company, user)),
    supplier_invoice_number="LF-77",
    arrival_number=77,
    default_dimensions=BAG,
  )
  await method(session, company, "accrual")
  body = (await client.get(url(si, "amount=1234.56&payment_account=1930"))).json()
  # The call the dashboard mark-paid route makes for this request.
  await entries.create_supplier_invoice_payment_entry(
    session, company, user.id, await fetched_invoice(session, si), 1234.56, "2026-09-21", None, "Leverantören AB", "1930"
  )
  assert body["lines"] == [as_preview(line, with_dimensions=True) for line in booked[0]["lines"]]
  for line in body["lines"]:
    assert line["dimensions"] == BAG
  assert body["document_dimensions"] == BAG


async def test_kontantmetod_the_cash_preview_carries_the_invoice_bag_on_every_line(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(session, company, user, supplier_name=None, ore_rounding=None, default_dimensions=BAG)
  await method(session, company, "cash")
  body = (await client.get(url(si))).json()
  assert [line["account_number"] for line in body["lines"]] == ["6110", "2641", "1930"]
  for line in body["lines"]:
    assert line["dimensions"] == BAG
  assert body["document_dimensions"] == BAG


async def test_an_untagged_invoice_previews_untagged_lines_and_offers_no_bag_for_added_rows(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(
    session, company, user, supplier_name=None, registration_journal_entry_id=str(await posted_entry(session, company, user)), default_dimensions={}
  )
  await method(session, company, "accrual")
  body = (await client.get(url(si))).json()
  assert len(body["lines"]) == 2
  for line in body["lines"]:
    assert "dimensions" not in line
  assert "document_dimensions" not in body


# ── A foreign-currency invoice previews SEK (#2955): 37.50 USD at 9.6414, registered at 361.55 kr on 2440.


async def usd(session: AsyncSession, company: UUID, user: User, *, supplier_name: str = "Supplier Inc", registration: str | None = None) -> str:
  supplier = await insert_supplier(session, company, user.id, supplier_id=str(uuid4()), name=supplier_name, supplier_type="eu_business")
  return await insert_si(
    session,
    company,
    user.id,
    supplier_id=supplier,
    currency="USD",
    exchange_rate=Decimal("9.6414"),
    subtotal=Decimal("37.5"),
    vat_amount=Decimal(0),
    total=Decimal("37.5"),
    total_sek=Decimal("361.55"),
    remaining_amount=Decimal("37.5"),
    paid_amount=Decimal(0),
    registration_journal_entry_id=registration or await registration_voucher(session, company, user, Decimal("361.55")),
    supplier_invoice_number="INV-9",
    arrival_number=9,
  )


async def test_the_ticket_37_50_usd_against_1686_previews_d_2440_361_55_k_1686_361_55(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await usd(session, company, user)
  await method(session, company, "accrual")
  res = await client.get(url(si, "amount=37.5&payment_account=1686"))
  assert res.status_code == 200
  body = res.json()
  assert triples(body["lines"]) == [["2440", 361.55, 0], ["1686", 0, 361.55]]
  assert (body["currency"], body["clearing_sek"], body["paid_sek"]) == ("USD", 361.55, 361.55)


async def test_amount_sek_above_the_cleared_sek_previews_the_kursforlust_on_7960(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await usd(session, company, user)
  await method(session, company, "accrual")
  body = (await client.get(url(si, "amount=37.5&payment_account=1930&amount_sek=365"))).json()
  assert triples(body["lines"]) == [["2440", 361.55, 0], ["1930", 0, 365], ["7960", 3.45, 0]]
  assert body["paid_sek"] == 365


async def test_the_preview_is_line_for_line_what_the_post_books_for_the_same_resolved_sek(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, booked: list[dict[str, Any]]
) -> None:
  si = await usd(session, company, user)
  await method(session, company, "accrual")
  body = (await client.get(url(si, "amount=37.5&payment_account=1930&amount_sek=358"))).json()
  # What the dashboard POST hands the generator: the resolver's clearing SEK and kursdifferens (361.55 - 358).
  await entries.create_supplier_invoice_payment_entry(
    session, company, user.id, await fetched_invoice(session, si), 361.55, "2026-09-15", 3.55, "Supplier Inc", "1930"
  )
  assert body["lines"] == [as_preview(line) for line in booked[0]["lines"]]
  assert next(line for line in body["lines"] if line["account_number"] == "3960")["credit_amount"] == 3.55


async def test_amount_sek_on_a_sek_invoice_is_a_400_not_silently_ignored(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user)
  res = await client.get(url(si, "amount=1234.56&amount_sek=1234.56"))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "VALIDATION_ERROR"
  assert error["details"]["field"] == "amount_sek"


async def test_an_ambiguous_ledger_refuses_to_preview_instead_of_guessing(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  registration = await registration_voucher(session, company, user, Decimal("361.55"))
  si = await usd(session, company, user, registration=registration)
  # Another invoice on the same registration verifikat.
  await insert_si(session, company, user.id, registration_journal_entry_id=registration)
  await method(session, company, "accrual")
  res = await client.get(url(si, "amount=37.5"))
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "SI_PAID_SEK_UNRESOLVED"
  assert error["details"]["reason"] == "registration_voucher_shared"
