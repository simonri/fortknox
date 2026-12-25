"""Port of src/app/api/supplier-invoices/[id]/mark-paid/preview/__tests__/route.test.ts (26): GET
/supplier-invoices/{id}/mark-paid/preview.

The builders and the SEK resolver run for real against rows, so the cases pin what matters: what the dialog shows is
what mark-paid books (#2852, #2955). The TS mocked the engine's findFiscalPeriod and createJournalEntry to compare
the preview with what the generators would book; `booked` does the same here. A deferred invoice's registration is
planned by the real Bokför dry run.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import engine
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.public_v1 import service as public_v1
from api.tests.banking.categorize_fakes import posted_entry, set_settings, tx
from api.tests.fixtures.pg import insert_cash_account, insert_fiscal_period
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.mark_paid_fakes import FakeSettlement, registration_voucher
from api.tests.purchasing.si_fakes import insert_payment_order, insert_si, insert_supplier, put
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The route plans and books through invoicing's settle-supplier-payment.
settles = pytest.mark.needs_stub("api.invoices.settle_supplier_payment.plan_supplier_settlement")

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


@settles
async def test_returns_409_while_a_signed_bank_payment_covers_the_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user)
  order = await insert_payment_order(session, company, user, si, status="accepted", requested_execution_date=date(2026, 10, 30), provider="open_payments")
  res = await client.get(url(si))
  assert res.status_code == 409
  error = res.json()["error"]
  assert (error["code"], error["details"]["payment_order_id"]) == ("SI_BANK_PAYMENT_UNDER_WAY", order)


# Every refusal is the POST's own: the dialog says why before anything is booked, in place of the rows.


@settles
async def test_refuses_an_amount_above_what_the_invoice_still_owes_as_the_post_refuses_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(session, company, user, status="partially_paid", total=Decimal(2000), paid_amount=Decimal(1000), remaining_amount=Decimal(1000))
  res = await client.get(url(si, "amount=1500&payment_account=1930"))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "MATCH_SI_AMOUNT_EXCEEDS_REMAINING"
  assert (error["details"]["remaining_amount"], error["details"]["excess"]) == (1000, 500)


@settles
async def test_refuses_a_credit_note_and_a_date_ahead_of_today_as_the_post_refuses_them(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  credit_note = await rounded_invoice(session, company, user, is_credit_note=True, status="credited")
  assert (await client.get(url(credit_note))).json()["error"]["code"] == "SI_PAID_NOT_PAYABLE"
  si = await rounded_invoice(session, company, user)
  assert (await client.get(url(si, "amount=1234.56&payment_date=2099-01-01"))).json()["error"]["code"] == "PAYMENT_DATE_IN_FUTURE"


@settles
async def test_shows_the_rows_beside_a_bank_row_that_may_be_this_payment(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  await method(session, company, "accrual")
  await tx(
    session,
    company,
    user,
    amount=Decimal("-1234.56"),
    tx_date=date.fromisoformat(today_iso_stockholm()),
    description="Leverantören AB",
    merchant_name="Leverantören AB",
    is_business=True,
  )
  # The duplicate warning is the POST's.
  assert (await client.post(f"/supplier-invoices/{si}/mark-paid", json={})).json()["error"]["code"] == "SI_PAID_LIKELY_DUPLICATE"
  assert (await client.get(url(si))).status_code == 200


@settles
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


@settles
async def test_with_no_account_named_it_previews_the_primary_bank_account(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  await set_settings(session, company, accounting_method="accrual", last_supplier_payment_account="1940")
  await insert_cash_account(session, company, "1931", is_primary=True)
  res = await client.get(url(si, "amount=1234.56"))
  assert res.status_code == 200
  # What the POST books; a last-used account is the dialog's to send.
  assert [line["account_number"] for line in res.json()["lines"]] == ["2440", "1931"]


@settles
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


@settles
async def test_kontantmetod_without_oresavrundning_exact_ore_no_3740_line(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user, supplier_name=None, ore_rounding=None)
  await method(session, company, "cash")
  body = (await client.get(url(si))).json()
  assert next(line for line in body["lines"] if line["account_number"] == "1930")["credit_amount"] == 1234.56
  assert not any(line["account_number"] == "3740" for line in body["lines"])


@settles
async def test_kontantmetod_a_partial_amount_is_refused_as_the_post_refuses_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(session, company, user)
  await method(session, company, "cash")
  res = await client.get(url(si, "amount=500&payment_account=1930"))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_CASH_PARTIAL_UNSUPPORTED"


@settles
async def test_faktureringsmetod_the_2440_clearing_preview_is_unchanged(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user, registration_journal_entry_id=str(await posted_entry(session, company, user)))
  await method(session, company, "accrual")
  body = (await client.get(url(si))).json()
  assert body["entry_type"] == "clearing"
  assert triples(body["lines"]) == [["2440", 1234.56, 0], ["1930", 0, 1234.56]]


# ── Dimensions travel with the lines


@settles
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


@settles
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


@settles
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


@settles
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


@settles
async def test_amount_sek_above_the_cleared_sek_previews_the_kursforlust_on_7960(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await usd(session, company, user)
  await method(session, company, "accrual")
  body = (await client.get(url(si, "amount=37.5&payment_account=1930&amount_sek=365"))).json()
  assert triples(body["lines"]) == [["2440", 361.55, 0], ["1930", 0, 365], ["7960", 3.45, 0]]
  assert body["paid_sek"] == 365


@settles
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


@settles
async def test_amount_sek_on_a_sek_invoice_is_a_400_not_silently_ignored(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user)
  res = await client.get(url(si, "amount=1234.56&amount_sek=1234.56"))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "VALIDATION_ERROR"
  assert error["details"]["field"] == "amount_sek"


@settles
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


# ── A deferred invoice paid before Bokför (defer_invoice_booking)


async def deferred(session: AsyncSession, company: UUID, user: User, **over: Any) -> str:
  """An unbooked invoice of a company that books in a separate step, in an open year."""
  si = await rounded_invoice(
    session, company, user, supplier_name=None, ore_rounding=None, **{"invoice_date": date(2026, 9, 1), "due_date": date(2026, 9, 30), **over}
  )
  await set_settings(session, company, accounting_method="accrual", defer_invoice_booking=True)
  await insert_fiscal_period(session, user.id, company)
  return si


@settles
async def test_shows_both_verifikat_the_registration_bokfor_books_first_then_the_2440_clearing(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await deferred(session, company, user)
  res = await client.get(url(si, "amount=1234.56&payment_account=1930&payment_date=2026-09-20"))
  assert res.status_code == 200, res.text
  body = res.json()
  assert body["books_registration_first"] is True
  assert body["registration_entry"]["entry_date"] == "2026-09-01"
  assert triples(body["registration_entry"]["lines"]) == [["6110", 987.65, 0], ["2641", 246.91, 0], ["2440", 0, 1234.56]]
  assert body["entry_type"] == "clearing"
  assert triples(body["lines"]) == [["2440", 1234.56, 0], ["1930", 0, 1234.56]]


@settles
async def test_answers_the_bokfor_refusal_the_post_would_give_with_registration_first(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await deferred(session, company, user, status="partially_paid", paid_amount=Decimal(200), remaining_amount=Decimal("1034.56"))
  res = await client.get(url(si, "amount=1034.56&payment_account=1930"))
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_BOOK_INVALID_STATUS"
  assert error["details"]["registration_first"] is True


@settles
async def test_without_a_payment_date_the_preview_judges_today_as_the_post_does(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await deferred(session, company, user)
  days: list[str] = []
  check = public_v1.check_period_lock

  async def recorded(session: Any, company_id: Any, day: str) -> dict[str, Any]:
    days.append(day)
    return await check(session, company_id, day)

  monkeypatch.setattr(public_v1, "check_period_lock", recorded)
  assert (await client.get(url(si))).status_code == 200
  # The payment date's own checks; the last is the registration's date.
  assert set(days) == {today_iso_stockholm(), "2026-09-01"}


@settles
async def test_an_invoice_that_needs_nothing_booked_first_previews_one_verifikat(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  si = await rounded_invoice(session, company, user)
  await method(session, company, "accrual")
  body = (await client.get(url(si))).json()
  assert body["books_registration_first"] is False
  assert body["registration_entry"] is None


async def test_a_payment_date_that_is_not_an_iso_date_is_a_400(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  si = await rounded_invoice(session, company, user)
  res = await client.get(url(si, "amount=10&payment_account=1930&payment_date=20-09-2026"))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "VALIDATION_ERROR"


# ── The door itself, over a plan of its own (the settlement is a stub)


async def test_the_door_asks_for_a_plan_past_the_duplicate_warning_and_shows_its_rows(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await usd(session, company, user)
  registration = {"entry_date": "2026-09-01", "lines": []}
  planner = FakeSettlement(
    monkeypatch, clearing_sek=Decimal("361.55"), exchange_rate_difference=Decimal("-3.45"), registration={"ok": True, "required": True, "entry": registration}
  )
  res = await client.get(url(si, "amount=37.5&amount_sek=365&payment_date=2026-09-20"))
  assert res.status_code == 200
  assert planner.inputs == [{"amount": 37.5, "amount_sek": 365, "payment_date": "2026-09-20", "payment_account": None, "force": True}]
  body = res.json()
  assert body["entry_type"] == "clearing"
  assert triples(body["lines"]) == [["2440", 361.55, 0], ["1931", 0, 365], ["7960", 3.45, 0]]
  assert (body["currency"], body["clearing_sek"], body["paid_sek"]) == ("USD", 361.55, 365)
  assert (body["books_registration_first"], body["registration_entry"]) == (True, registration)
  assert (body["invoice_already_booked"], body["accounting_method"]) == (True, "accrual")


async def test_the_door_shows_the_cash_entry_the_plan_routes_to(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await rounded_invoice(session, company, user)
  FakeSettlement(monkeypatch, use_cash_entry=True, invoice_already_booked=False, accounting_method="cash")
  body = (await client.get(url(si))).json()
  assert body["entry_type"] == "cash"
  assert triples(body["lines"]) == [["6110", 987.65, 0], ["2641", 246.91, 0], ["1931", 0, 1235], ["3740", 0.44, 0]]
  assert (body["clearing_sek"], body["paid_sek"]) == (None, 1235)
  assert (body["books_registration_first"], body["registration_entry"]) == (False, None)


async def test_the_door_answers_the_plans_refusal(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  si = await rounded_invoice(session, company, user)
  FakeSettlement(monkeypatch).refusal = OperationOutcome(ok=False, code="PAYMENT_DATE_IN_FUTURE", details={"field": "payment_date"})
  res = await client.get(url(si))
  assert res.status_code == 400
  assert (res.json()["error"]["code"], res.json()["error"]["details"]) == ("PAYMENT_DATE_IN_FUTURE", {"field": "payment_date"})
