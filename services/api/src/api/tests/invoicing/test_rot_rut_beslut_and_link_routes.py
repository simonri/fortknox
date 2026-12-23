"""Ports of src/app/api/rot-rut/beslut/__tests__/route.test.ts (POST /rot-rut/beslut/import, 4 cases) and
payout-requests/[id]/link-voucher/__tests__/route.test.ts (GET/POST link-voucher, 10 cases) over real begäran rows and
posted verifikat. Where the TS mocked linkRotRutPayoutVoucher, the case reaches the same outcome through the real
link_rot_rut_payout_voucher port (an unknown request, a voucher in use, a mismatching 1513 credit)."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.invoicing.conftest import encrypt_personnummer, insert_invoice, upsert_settings
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PNR = "193610058590"
OTHER_REQUEST_ID = UUID("33333333-3333-4333-8333-333333333333")
URL = f"/rot-rut/payout-requests/{REQUEST_ID}/link-voucher"


def make_beslut_file(**overrides: Any) -> dict[str, Any]:
  return {
    "version": "1",
    "utforare": "168780003656",
    "beslut": [
      {"namn": "ROT 2026-07-02", "referensnummer": "20260000185-01", "arenden": [{"personnummer": PNR, "fakturanummer": "96458", "godkantBelopp": 2000}]}
    ],
    **overrides,
  }


async def add_item(session: AsyncSession, company: UUID, user: User, amount: int, *, request_id: UUID = REQUEST_ID, **invoice: Any) -> UUID:
  invoice = {"invoice_number": f"F-{uuid4().hex[:6]}", **invoice}
  invoice_id = await insert_invoice(session, company, user.id, status="paid", deduction_total=amount, **invoice)
  item_id = (
    await session.execute(
      text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, :a) RETURNING id"),
      {"r": request_id, "i": invoice_id, "a": amount},
    )
  ).scalar_one()
  return item_id


# ── beslut/__tests__/route.test.ts ───────────────────────────────────────────────────────────────────────────────


class TestBeslutImport:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/rot-rut/beslut/import", json=make_beslut_file())).status_code == 401

  async def test_returns_400_on_a_malformed_beslutsfil(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/rot-rut/beslut/import", json={"version": "1", "utforare": "not-digits", "beslut": []})
    assert res.status_code == 400

  async def test_returns_400_rot_rut_beslut_wrong_company_when_utforare_mismatches(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await upsert_settings(session, company, user.id, org_number="556123-4567")
    res = await client.post("/rot-rut/beslut/import", json=make_beslut_file())
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_BESLUT_WRONG_COMPANY"

  async def test_imports_a_matching_beslut_and_returns_per_beslut_outcomes(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await upsert_settings(session, company, user.id, org_number="878000-3656")
    await insert_request(session, company, user, status="submitted")
    item = await add_item(session, company, user, 3000, invoice_number="96458", deduction_personnummer_encrypted=encrypt_personnummer(PNR))
    res = await client.post("/rot-rut/beslut/import", json=make_beslut_file())
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["imported"], data["errors"]) == (1, 0)
    assert data["results"][0]["status"] == "imported"
    assert data["results"][0]["request_id"] == str(REQUEST_ID)
    assert data["results"][0]["decided_total"] == 2000
    row = await request_row(session)
    assert (float(row["decided_total"]), row["skv_referensnummer"], row["status"]) == (2000, "20260000185-01", "submitted")
    assert float(await session.scalar(text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE id = :id"), {"id": item})) == 2000
    # Re-importing the same beslut is idempotent.
    again = (await client.post("/rot-rut/beslut/import", json=make_beslut_file())).json()["data"]
    assert (again["imported"], again["already_imported"]) == (0, 1)


# ── payout-requests/[id]/link-voucher/__tests__/route.test.ts ────────────────────────────────────────────────────


async def payout_voucher(session: AsyncSession, company: UUID, user: User, credit_1513: float = 671.25, bank: float = 671) -> UUID:
  """A posted hand-booked payout: 1930 debit, 3740 öresavrundning, 1513 credit."""
  lines: list[tuple[str, float, float]] = [("1930", bank, 0), ("1513", 0, credit_1513)]
  if credit_1513 != bank:
    lines.insert(1, ("3740", round(credit_1513 - bank, 2), 0) if credit_1513 > bank else ("3740", 0, round(bank - credit_1513, 2)))
  return await posted_entry(session, company, user, lines)


class TestLinkVoucherPost:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json={"journal_entry_id": str(UUID(int=4))})).status_code == 401

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"journal_entry_id": "A177"})).status_code == 400

  async def test_returns_404_when_the_request_is_not_in_the_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    voucher = await payout_voucher(session, company, user)
    res = await client.post(URL, json={"journal_entry_id": str(voucher)})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ROT_RUT_REQUEST_NOT_FOUND"

  async def test_links_the_voucher_always_including_the_route_request(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_request(session, company, user, status="submitted", requested_total=371)
    await insert_request(session, company, user, id=OTHER_REQUEST_ID, status="submitted", requested_total=300, name="ROT 2")
    await add_item(session, company, user, 371)
    await add_item(session, company, user, 300, request_id=OTHER_REQUEST_ID)
    voucher = await payout_voucher(session, company, user)
    res = await client.post(URL, json={"journal_entry_id": str(voucher), "request_ids": [str(OTHER_REQUEST_ID), str(REQUEST_ID)]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["expected_total"], data["voucher_1513_credit"], data["bank_amount"], data["rounding"]) == (671, 671.25, 671, 0.25)
    assert sorted(r["request_id"] for r in data["requests"]) == sorted([str(REQUEST_ID), str(OTHER_REQUEST_ID)])
    for request_id in (REQUEST_ID, OTHER_REQUEST_ID):
      row = await request_row_of(session, request_id)
      assert (row["status"], row["settlement_journal_entry_id"]) == ("paid", voucher)

  async def test_returns_409_when_the_voucher_already_settles_another_request(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    voucher = await payout_voucher(session, company, user)
    await insert_request(session, company, user, status="submitted", requested_total=671)
    await insert_request(session, company, user, id=OTHER_REQUEST_ID, status="paid", name="ROT 2", settlement_journal_entry_id=voucher, decided_total=671)
    res = await client.post(URL, json={"journal_entry_id": str(voucher)})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ROT_RUT_LINK_VOUCHER_IN_USE"

  async def test_returns_400_when_the_1513_amount_does_not_match(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, status="submitted", requested_total=671)
    await add_item(session, company, user, 671)
    voucher = await payout_voucher(session, company, user, credit_1513=900, bank=900)
    res = await client.post(URL, json={"journal_entry_id": str(voucher)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_LINK_AMOUNT_MISMATCH"
    assert res.json()["error"]["details"]["voucher_1513_credit"] == 900
    assert (await request_row(session))["settlement_journal_entry_id"] is None


async def request_row_of(session: AsyncSession, request_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM rot_rut_payout_requests WHERE id = :id"), {"id": request_id})).mappings().one())


class TestLinkVoucherGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_returns_404_for_an_unknown_request(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(URL)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ROT_RUT_REQUEST_NOT_FOUND"

  async def test_lists_candidates_dated_from_the_day_the_request_was_created(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    voucher = await payout_voucher(session, company, user)  # dated 2020-06-15
    await insert_request(session, company, user, created_at=date(2020, 6, 15))
    data = (await client.get(URL)).json()["data"]
    assert [(c["journal_entry_id"], c["receivable_credit"], c["bank_amount"]) for c in data] == [(str(voucher), 671.25, 671)]
    # A begäran created the day after the voucher sees none.
    await session.execute(text("UPDATE rot_rut_payout_requests SET created_at = '2020-06-16' WHERE id = :id"), {"id": REQUEST_ID})
    assert (await client.get(URL)).json()["data"] == []

  async def test_under_kontantmetoden_also_offers_two_step_payouts_of_the_expected_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    lines = [("1930", 3000, 0), ("3001", 0, 2400), ("2611", 0, 600)]
    voucher = await posted_entry(session, company, user, lines)
    await insert_request(session, company, user, created_at=date(2020, 6, 15), requested_total=3750, decided_total=3000)
    await upsert_settings(session, company, user.id, accounting_method="accrual")
    assert (await client.get(URL)).json()["data"] == []
    # The beslut's 3 000 kr, not the requested 3 750.
    await upsert_settings(session, company, user.id, accounting_method="cash")
    data = (await client.get(URL)).json()["data"]
    assert [(c["journal_entry_id"], c["share_credit"], c["receivable_credit"]) for c in data] == [(str(voucher), 3000, 0)]
