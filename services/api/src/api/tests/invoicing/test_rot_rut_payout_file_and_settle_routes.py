"""Ports of the eligible, payout-file and settle cases of src/app/api/rot-rut/__tests__/routes.test.ts (21 of 27; the
list and PATCH cases are in test_rot_rut_payout_request_routes.py) and gron-teknik-routes.test.ts (10 of 11; the
request-history filter case is there too), over real invoices, begäran rows and the real engine.

Where the TS queued Supabase rows, the case inserts them; where it mocked createRotRutPayoutEntry or
getPayoutOreRounding, the case books through the real engine and asserts the verifikat (the 0,40 kr öre rounding
comes from a real invoice voucher carrying 3 000,40 on 1513). A queued read error is a read the database refuses.
"""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import rot_rut_service, rot_rut_settle
from api.models.user import User
from api.tests.invoicing.conftest import encrypt_personnummer, insert_invoice, upsert_settings
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_ID = UUID("33333333-3333-4333-8333-333333333333")
GRON_ID = UUID("44444444-4444-4444-8444-444444444444")
ROT_ID = UUID("55555555-5555-4555-8555-555555555555")
# Skatteverket official example personnummer (synthetic).
PNR = "198406012388"


def rot_item(**overrides: Any) -> dict[str, Any]:
  """makeRotItem: 10 000 kr snickeri at 25 %, ROT 3 000 kr, 25 hours BYGG on a fastighet."""
  return {
    "description": "Snickeri",
    "quantity": 1,
    "unit": "tim",
    "unit_price": 10000,
    "line_total": 10000,
    "vat_rate": 25,
    "vat_amount": 2500,
    "deduction_type": "rot",
    "deduction_amount": 3000,
    "labor_hours": 25,
    "work_type": "BYGG",
    "housing_designation": "Stockholm Vasastan 1:23",
    **overrides,
  }


def gron_item(**overrides: Any) -> dict[str, Any]:
  """gronItem: a laddbox installation, 16 000 + 4 000 moms, grön teknik 10 000 kr over 20 hours."""
  return {
    "line_type": "product",
    "description": "Laddbox med installation",
    "quantity": 1,
    "unit": "st",
    "unit_price": 16000,
    "line_total": 16000,
    "vat_rate": 25,
    "vat_amount": 4000,
    "deduction_type": "gron_teknik",
    "deduction_amount": 10000,
    "labor_hours": 20,
    "work_type": "INSTALLATION_LADDPUNKT",
    "housing_designation": "Exempelby 1:1",
    **overrides,
  }


async def paid_invoice(
  session: AsyncSession, company: UUID, user: User, *, invoice_id: UUID = INVOICE_ID, items: list[dict[str, Any]] | None = None, **columns: Any
) -> UUID:
  """makePaidRotInvoice: paid 2026-06-20, deduction 3 000 kr, the buyer's personnummer encrypted, one ROT line."""
  values: dict[str, Any] = {
    "id": invoice_id,
    "invoice_number": "F-1001",
    "status": "paid",
    "paid_at": "2026-06-20T10:00:00Z",
    "deduction_total": 3000,
    "deduction_personnummer_encrypted": encrypt_personnummer(PNR),
    **columns,
  }
  if isinstance(values["paid_at"], str):
    values["paid_at"] = _timestamp(values["paid_at"])
  invoice_id = await insert_invoice(session, company, user.id, **values)
  for sort_order, item in enumerate(items if items is not None else [rot_item()]):
    row = {"invoice_id": invoice_id, "sort_order": sort_order, **item}
    await session.execute(text(f"INSERT INTO invoice_items ({', '.join(row)}) VALUES ({', '.join(f':{k}' for k in row)})"), row)
  return invoice_id


def _timestamp(value: str) -> datetime:
  return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def hold(session: AsyncSession, company: UUID, user: User, invoice_id: UUID, *, status: str, name: str = "ROT juli") -> None:
  """A begäran in `status` holding the invoice."""
  await insert_request(session, company, user, status=status, name=name, **({"decided_total": 3000} if status in ("paid", "partially_paid") else {}))
  await session.execute(
    text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, 3000)"), {"r": REQUEST_ID, "i": invoice_id}
  )


async def refuse_reads(monkeypatch: pytest.MonkeyPatch) -> None:
  """The queued `{ data: null, error: { message: 'boom' } }` on the first read."""
  original = rot_rut_service._page

  async def failing(session: AsyncSession, sql: str, params: dict[str, Any], from_: int, to: int) -> dict[str, Any]:
    await original(session, "SELECT * FROM (SELECT 1 / 0) AS boom", {}, from_, to)
    raise AssertionError("unreachable")

  monkeypatch.setattr(rot_rut_service, "_page", failing)


# ── GET /api/rot-rut/eligible ────────────────────────────────────────────────────────────────────────────────────


class TestEligible:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/rot-rut/eligible")).status_code == 401

  async def test_splits_invoices_into_eligible_and_blocked(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await paid_invoice(session, company, user)
    await paid_invoice(session, company, user, invoice_id=OTHER_ID, invoice_number="F-BAD", items=[rot_item(labor_hours=None)])
    res = await client.get("/rot-rut/eligible", params={"type": "rot"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert [e["invoice_id"] for e in data["eligible"]] == [str(INVOICE_ID)]
    assert data["eligible"][0]["begart_belopp"] == 3000
    assert [b["code"] for b in data["blocked"]] == ["MISSING_HOURS"]

  async def test_surfaces_invoices_held_by_an_in_flight_request_as_already_requested(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await hold(session, company, user, await paid_invoice(session, company, user), status="submitted")
    data = (await client.get("/rot-rut/eligible")).json()["data"]
    assert data["eligible"] == []
    assert [b["code"] for b in data["blocked"]] == ["ALREADY_REQUESTED"]
    assert "ROT juli" in data["blocked"][0]["message"]

  async def test_hides_invoices_whose_request_is_already_decided(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await hold(session, company, user, await paid_invoice(session, company, user), status="submitted")
    await session.execute(text("UPDATE rot_rut_payout_requests SET status = 'paid', decided_total = 3000 WHERE id = :id"), {"id": REQUEST_ID})
    data = (await client.get("/rot-rut/eligible")).json()["data"]
    assert (data["eligible"], data["blocked"]) == ([], [])

  async def test_returns_500_on_database_error(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    await refuse_reads(monkeypatch)
    res = await client.get("/rot-rut/eligible")
    assert res.status_code == 500


class TestEligibleGronTeknik:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/rot-rut/eligible?type=gron_teknik")).status_code == 401

  async def _both(self, session: AsyncSession, company: UUID, user: User) -> None:
    await paid_invoice(session, company, user, invoice_id=GRON_ID, paid_at="2026-09-20T10:00:00Z", deduction_total=10000, items=[gron_item()])
    await paid_invoice(
      session,
      company,
      user,
      invoice_id=ROT_ID,
      invoice_number="F-1002",
      paid_at="2026-09-20T10:00:00Z",
      deduction_total=6000,
      items=[gron_item(deduction_type="rot", work_type="EL", deduction_amount=6000)],
    )

  async def test_lists_paid_gron_teknik_invoices_with_the_e_tjanst_figures_and_counts_rot_rut_ones(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self._both(session, company, user)
    res = await client.get("/rot-rut/eligible", params={"type": "gron_teknik"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["type"] == "gron_teknik"
    assert [e["invoice_id"] for e in data["eligible"]] == [str(GRON_ID)]
    assert data["eligible"][0]["begart_belopp"] == 10000
    (installation,) = data["eligible"][0]["installations"]
    assert (installation["work_type"], installation["kostnad"], installation["betalt_belopp"]) == ("INSTALLATION_LADDPUNKT", 20000, 10000)
    assert data["blocked"] == []
    assert data["other_type_counts"] == {"rot": 1}

  async def test_counts_gron_teknik_invoices_on_the_rot_list_instead_of_offering_them_for_a_hus_file(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await self._both(session, company, user)
    data = (await client.get("/rot-rut/eligible", params={"type": "rot"})).json()["data"]
    assert [e["invoice_id"] for e in data["eligible"]] == [str(ROT_ID)]
    assert data["blocked"] == []
    assert data["other_type_counts"] == {"gron_teknik": 1}

  async def test_reads_an_unknown_type_as_rot_as_it_always_has(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/rot-rut/eligible", params={"type": "green"})
    assert res.json()["data"]["type"] == "rot"


# ── POST /api/rot-rut/payout-file ────────────────────────────────────────────────────────────────────────────────

VALID_BODY = {"deduction_type": "rot", "invoice_ids": [str(INVOICE_ID)]}
GRON_BODY = {"deduction_type": "gron_teknik", "invoice_ids": [str(GRON_ID)]}


async def gron_invoice(session: AsyncSession, company: UUID, user: User, items: list[dict[str, Any]], deduction: int) -> None:
  # Large enough that the customer's share covers what is requested.
  await paid_invoice(
    session,
    company,
    user,
    invoice_id=GRON_ID,
    paid_at="2026-09-20T10:00:00Z",
    subtotal=56000,
    vat_amount=14000,
    total=70000,
    deduction_total=deduction,
    items=items,
  )


async def requests_of(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM rot_rut_payout_requests WHERE company_id = :c"), {"c": company})).mappings().all()]


class TestPayoutFile:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/rot-rut/payout-file", json=VALID_BODY)).status_code == 401

  async def test_returns_400_on_invalid_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/rot-rut/payout-file", json={"deduction_type": "gront", "invoice_ids": []})
    assert res.status_code == 400

  async def test_generates_the_file_records_the_request_and_archives_the_document(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await paid_invoice(session, company, user)
    res = await client.post("/rot-rut/payout-file", json=VALID_BODY)
    assert res.status_code == 200
    data = res.json()["data"]
    assert "<ns2:RotBegaran>" in data["xml"]
    assert f"<ns2:Kopare>{PNR}</ns2:Kopare>" in data["xml"]
    assert "<ns2:BegartBelopp>3000</ns2:BegartBelopp>" in data["xml"]
    assert len(data["arenden"]) == 1
    (stored,) = await requests_of(session, company)
    assert data["request"]["id"] == str(stored["id"])
    assert (stored["status"], stored["requested_total"], stored["deduction_type"]) == ("generated", Decimal(3000), "rot")
    items = (
      await session.execute(text("SELECT invoice_id, requested_amount FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": stored["id"]})
    ).all()
    assert [(i.invoice_id, i.requested_amount) for i in items] == [(INVOICE_ID, Decimal(3000))]
    # The XML is archived as räkenskapsinformation and the begäran points at it.
    assert stored["file_document_id"] is not None
    assert data["request"]["file_document_id"] == str(stored["file_document_id"])
    doc = (await session.execute(text("SELECT file_name FROM document_attachments WHERE id = :id"), {"id": stored["file_document_id"]})).scalar_one()
    assert doc == data["file_name"]

  async def test_rejects_all_or_nothing_when_a_selected_invoice_is_blocked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await paid_invoice(session, company, user)
    await paid_invoice(session, company, user, invoice_id=OTHER_ID, invoice_number="F-1002", status="sent")
    res = await client.post("/rot-rut/payout-file", json={"deduction_type": "rot", "invoice_ids": [str(INVOICE_ID), str(OTHER_ID)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_INVOICES_BLOCKED"
    assert await requests_of(session, company) == []

  async def test_rejects_a_file_that_mixes_payment_years(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await paid_invoice(session, company, user)
    await paid_invoice(session, company, user, invoice_id=OTHER_ID, invoice_number="F-2025", paid_at="2025-12-30T10:00:00Z")
    # The fetch reads in insertion order: the 2026 invoice opens the file.
    await session.execute(text("UPDATE invoices SET created_at = created_at + interval '1 second' WHERE id = :id"), {"id": OTHER_ID})
    res = await client.post("/rot-rut/payout-file", json={"deduction_type": "rot", "invoice_ids": [str(INVOICE_ID), str(OTHER_ID)]})
    assert res.status_code == 400
    error = res.json()["error"]
    assert error["code"] == "ROT_RUT_INVOICES_BLOCKED"
    assert [(b["invoice_id"], b["code"]) for b in error["details"]["blockers"]] == [(str(OTHER_ID), "MIXED_PAYMENT_YEARS")]

  async def test_returns_404_when_an_invoice_id_does_not_belong_to_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/rot-rut/payout-file", json=VALID_BODY)
    assert res.status_code == 404
    assert res.json()["error"]["details"] == {"missing_invoice_ids": [str(INVOICE_ID)]}

  async def test_maps_the_double_request_trigger_to_409_and_rolls_back_the_header_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # The invoice already sits in an active begäran: enforce_single_active_rot_rut_request refuses the item.
    await hold(session, company, user, await paid_invoice(session, company, user), status="generated")
    res = await client.post("/rot-rut/payout-file", json=VALID_BODY)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ROT_RUT_INVOICE_CONFLICT"
    assert [r["id"] for r in await requests_of(session, company)] == [REQUEST_ID]

  async def test_gron_teknik_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/rot-rut/payout-file", json=GRON_BODY)).status_code == 401

  async def test_returns_400_for_a_deduction_type_that_has_no_file_without_touching_invoices(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(rot_rut_service, "_page", lambda *args: calls.append(args))
    res = await client.post("/rot-rut/payout-file", json={**GRON_BODY, "deduction_type": "green"})
    assert res.status_code == 400
    assert calls == []

  async def test_gron_teknik_returns_404_when_an_invoice_is_not_the_companys(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/rot-rut/payout-file", json=GRON_BODY)).status_code == 404

  async def test_returns_400_when_the_company_has_no_usable_org_number_for_utforare(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await gron_invoice(session, company, user, [gron_item()], 10000)
    await upsert_settings(session, company, user.id, org_number=None, entity_type="aktiebolag")
    await session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": company})
    res = await client.post("/rot-rut/payout-file", json=GRON_BODY)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_COMPANY_ORG_NUMBER_INVALID"
    assert await requests_of(session, company) == []

  async def test_generates_the_gron_teknik_file_and_records_one_begaran_item_per_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    solar = gron_item(work_type="INSTALLATION_SOLCELLER", unit_price=40000, line_total=40000, vat_amount=10000, deduction_amount=7500, labor_hours=30)
    await gron_invoice(session, company, user, [gron_item(), solar], 17500)
    await upsert_settings(session, company, user.id, org_number="556677-8899", entity_type="aktiebolag")
    res = await client.post("/rot-rut/payout-file", json=GRON_BODY)
    assert res.status_code == 200
    data = res.json()["data"]
    assert re.fullmatch(r"gron_teknik_begaran_\d{4}-\d{2}-\d{2}\.xml", data["file_name"])
    assert "<TypAvBegaran>GRON_TEKNIK</TypAvBegaran>" in data["xml"]
    assert "<Utforare>165566778899</Utforare>" in data["xml"]
    assert [a["work_type"] for a in data["arenden"]] == ["INSTALLATION_SOLCELLER", "INSTALLATION_LADDPUNKT"]
    (stored,) = await requests_of(session, company)
    assert (stored["deduction_type"], stored["requested_total"]) == ("gron_teknik", Decimal(17500))
    assert re.fullmatch(r"GT \d{4}-\d{2}-\d{2}", stored["name"])
    items = (
      await session.execute(text("SELECT invoice_id, requested_amount FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": stored["id"]})
    ).all()
    assert [(i.invoice_id, i.requested_amount) for i in items] == [(GRON_ID, Decimal(17500))]

  async def test_blocks_a_gron_teknik_invoice_id_sent_as_rot_with_a_pointer_to_the_gron_teknik_file(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await paid_invoice(session, company, user, invoice_id=GRON_ID, paid_at="2026-09-20T10:00:00Z", deduction_total=10000, items=[gron_item()])
    res = await client.post("/rot-rut/payout-file", json={"deduction_type": "rot", "invoice_ids": [str(GRON_ID)]})
    assert res.status_code == 400
    (blocker,) = res.json()["error"]["details"]["blockers"]
    assert blocker["code"] == "NO_DEDUCTION_OF_TYPE"
    assert "fil för grön teknik" in blocker["message"]


# ── POST /api/rot-rut/payout-requests/[id]/settle ────────────────────────────────────────────────────────────────

SETTLE_URL = f"/rot-rut/payout-requests/{REQUEST_ID}/settle"
SETTLE_BODY = {"payment_date": "2026-07-10"}


async def open_2026(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))


async def entry_lines(session: AsyncSession, entry_id: str) -> list[tuple[str, Decimal, Decimal]]:
  rows = (
    await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY account_number"),
      {"id": entry_id},
    )
  ).all()
  return [(r.account_number, r.debit_amount, r.credit_amount) for r in rows]


class TestSettle:
  async def test_refuses_a_date_ahead_of_today(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user)
    res = await client.post(SETTLE_URL, json={"payment_date": "2099-01-01"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PAYMENT_DATE_IN_FUTURE"
    assert (await request_row(session))["settlement_journal_entry_id"] is None

  async def test_returns_404_for_an_unknown_request(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(SETTLE_URL, json=SETTLE_BODY)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ROT_RUT_REQUEST_NOT_FOUND"

  async def test_refuses_an_already_settled_request(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await open_2026(session, company, user)
    entry, _ = await insert_entry(session, company, user.id, period, [("1930", 3000, 0), ("1513", 0, 3000)], voucher_series="Z")
    await insert_request(session, company, user, status="paid", decided_total=3000, settlement_journal_entry_id=entry)
    res = await client.post(SETTLE_URL, json=SETTLE_BODY)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_SETTLE_INVALID_STATE"
    assert res.json()["error"]["details"] == {"status": "paid", "already_settled": True}

  async def test_books_the_payout_and_completes_the_request_as_paid(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    period = await open_2026(session, company, user)
    # The invoice voucher carries 3 000,40 on 1513; the begäran asked for the truncated 3 000.
    invoice_entry, _ = await insert_entry(
      session, company, user.id, period, [("1510", "9499.60", 0), ("1513", "3000.40", 0), ("3001", 0, 10000), ("2611", 0, 2500)], voucher_series="Z"
    )
    invoice = await insert_invoice(
      session, company, user.id, status="paid", invoice_number="F-1001", deduction_total=Decimal("3000.40"), journal_entry_id=invoice_entry
    )
    await insert_request(session, company, user, status="submitted")
    item = (
      await session.execute(
        text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, 3000) RETURNING id"),
        {"r": REQUEST_ID, "i": invoice},
      )
    ).scalar_one()

    res = await client.post(SETTLE_URL, json=SETTLE_BODY)
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["request"]["status"] == "paid"
    entry_id = data["journal_entry_id"]
    # The öre the invoices carry beyond the requested kronor clears too (3740).
    assert await entry_lines(session, entry_id) == [
      ("1513", Decimal(0), Decimal("3000.40")),
      ("1930", Decimal(3000), Decimal(0)),
      ("3740", Decimal("0.40"), Decimal(0)),
    ]
    entry = (await session.execute(text("SELECT entry_date, status FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
    assert (entry.entry_date, entry.status) == (date(2026, 7, 10), "posted")
    row = await request_row(session)
    assert (str(row["settlement_journal_entry_id"]), row["decided_total"]) == (entry_id, Decimal(3000))
    decided = await session.scalar(text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE id = :id"), {"id": item})
    assert decided == Decimal(3000)

  async def test_forwards_bank_account_to_the_engine(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await open_2026(session, company, user)
    await insert_request(session, company, user, status="submitted")
    res = await client.post(SETTLE_URL, json={"payment_date": "2026-07-10", "bank_account": "1920"})
    assert res.status_code == 200
    assert await entry_lines(session, res.json()["data"]["journal_entry_id"]) == [("1513", Decimal(0), Decimal(3000)), ("1920", Decimal(3000), Decimal(0))]

  async def test_rejects_a_non_19xx_bank_account(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(SETTLE_URL, json={"payment_date": "2026-07-10", "bank_account": "3001"})
    assert res.status_code == 400

  async def test_books_a_partial_payout_as_partially_paid_once_the_beslut_is_recorded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await open_2026(session, company, user)
    await insert_request(session, company, user, status="submitted", decided_total=2000)
    res = await client.post(SETTLE_URL, json={"payment_date": "2026-07-10", "amount": 2000})
    assert res.status_code == 200
    assert res.json()["data"]["request"]["status"] == "partially_paid"
    assert await entry_lines(session, res.json()["data"]["journal_entry_id"]) == [("1513", Decimal(0), Decimal(2000)), ("1930", Decimal(2000), Decimal(0))]

  async def test_refuses_a_partial_settlement_before_the_beslut_is_recorded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    booked: list[Any] = []
    monkeypatch.setattr(rot_rut_settle.rot_rut_entries, "create_rot_rut_payout_entry", lambda *a: booked.append(a))
    await insert_request(session, company, user, status="submitted")
    res = await client.post(SETTLE_URL, json={"payment_date": "2026-07-10", "amount": 2000})
    assert res.status_code != 200
    assert res.json()["error"]["code"] == "ROT_RUT_SETTLE_INVALID_STATE"
    assert booked == []

  async def test_returns_500_and_does_not_update_the_request_when_the_engine_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def period_locked(*args: Any) -> Any:
      raise Exception("period locked")

    monkeypatch.setattr(rot_rut_settle.rot_rut_entries, "create_rot_rut_payout_entry", period_locked)
    await insert_request(session, company, user, status="submitted")
    res = await client.post(SETTLE_URL, json=SETTLE_BODY)
    assert res.status_code == 500
    row = await request_row(session)
    assert (row["status"], row["settlement_journal_entry_id"]) == ("submitted", None)
