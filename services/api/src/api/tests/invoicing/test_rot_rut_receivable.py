"""Port of src/lib/invoices/__tests__/rot-rut-receivable.test.ts (13): get_request_receivable and
get_payout_ore_rounding over real begäran items, invoices, payments and vouchers. Where the TS queued the four lookups'
rows, the case inserts them; the 1513 filter and the company filter are cases with a row each must leave out."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices.rot_rut_receivable import get_payout_ore_rounding, get_request_receivable
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.period: UUID | None = None

  async def voucher(self, debit_1513: float | None, *, status: str = "posted") -> UUID:
    """A posted verifikat debiting 1513 (with a 1510 line the lookup must skip), or with no 1513 line."""
    if self.period is None:
      self.period = await insert_period(self.session, self.company, self.user.id)
    lines: list[tuple[str, Any, Any]] = [("1510", 100, 0), ("3001", 0, 100)]
    if debit_1513 is not None:
      lines = [("1513", debit_1513, 0), ("1510", 100, 0), ("3001", 0, debit_1513 + 100)]
    entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, entry_date=date(2026, 6, 15))
    if status != "posted":
      async with replica(self.session):
        await self.session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": entry})
    return entry

  async def reverse(self, entry: UUID) -> None:
    storno = await self.voucher(None)
    async with replica(self.session):
      await self.session.execute(text("UPDATE journal_entries SET reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": entry})

  async def invoice(self, requested: float, journal_entry_id: UUID | None, company: UUID | None = None) -> UUID:
    invoice_id = await insert_invoice(
      self.session, company or self.company, self.user.id, status="paid", invoice_number=f"F-{uuid4().hex[:6]}", journal_entry_id=journal_entry_id
    )
    # A foreign invoice on the begäran is refused by the same-company trigger: written past it, as the TS queued it.
    async with replica(self.session):
      await self.session.execute(
        text("INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount) VALUES (:r, :i, :a)"),
        {"r": REQUEST_ID, "i": invoice_id, "a": requested},
      )
    return invoice_id

  async def payment(self, invoice_id: UUID, journal_entry_id: UUID) -> None:
    await self.session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)
        VALUES (:u, :c, :i, '2026-06-20', 100, :je)
      """),
      {"u": self.user.id, "c": self.company, "i": invoice_id, "je": journal_entry_id},
    )


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  await insert_request(session, company, user, requested_total=671)
  return World(session, company, user)


async def receivable(world: World) -> dict[str, Any]:
  return await get_request_receivable(world.session, world.company, REQUEST_ID)


class TestGetRequestReceivable:
  async def test_fakturametod_reads_the_1513_debit_on_the_invoice_voucher(self, world: World) -> None:
    invoice = await world.invoice(671, await world.voucher(671.25))
    assert await receivable(world) == {
      "attributable": True,
      "invoices": [{"invoiceId": str(invoice), "requested": 671, "receivable": 671.25, "rounding": 0.25}],
      "receivable": 671.25,
      "rounding": 0.25,
    }

  async def test_kontantmetod_reads_the_1513_debits_on_the_payment_vouchers(self, world: World) -> None:
    invoice = await world.invoice(1500, None)
    await world.payment(invoice, await world.voucher(750.3))
    await world.payment(invoice, await world.voucher(750.3))
    result = await receivable(world)
    assert (result["attributable"], result["receivable"], result["rounding"]) == (True, 1500.6, 0.6)

  async def test_sums_the_remainder_over_several_invoices(self, world: World) -> None:
    await world.invoice(671, await world.voucher(671.75))
    await world.invoice(1200, await world.voucher(1200.5))
    result = await receivable(world)
    assert (result["attributable"], result["receivable"], result["rounding"]) == (True, 1872.25, 1.25)

  async def test_whole_kronor_receivable_attributable_with_zero_rounding(self, world: World) -> None:
    await world.invoice(3000, await world.voucher(3000))
    result = await receivable(world)
    assert (result["attributable"], result["rounding"]) == (True, 0)

  async def test_a_reversed_invoice_voucher_carries_no_receivable_not_attributable(self, world: World) -> None:
    voucher = await world.voucher(671)
    await world.reverse(voucher)
    await world.invoice(671, voucher)
    assert (await receivable(world))["attributable"] is False

  async def test_a_remainder_of_a_krona_or_more_is_not_rounding(self, world: World) -> None:
    await world.invoice(671, await world.voucher(672))
    assert (await receivable(world))["attributable"] is False

  async def test_one_unattributable_invoice_makes_the_whole_begaran_unattributable(self, world: World) -> None:
    await world.invoice(671, await world.voucher(671.25))
    await world.invoice(500, await world.voucher(450))
    assert (await receivable(world))["attributable"] is False

  async def test_a_voucher_shared_by_two_invoices_cannot_be_split_not_attributable(self, world: World) -> None:
    batch = await world.voucher(1171)
    for requested in (671, 500):
      await world.payment(await world.invoice(requested, None), batch)
    assert (await receivable(world))["attributable"] is False

  async def test_an_invoice_outside_the_company_is_not_found_not_attributable(self, world: World) -> None:
    other = await make_company(world.session, world.user)
    await world.invoice(671, None, company=other)
    assert (await receivable(world))["attributable"] is False


REQUEST = {"id": str(REQUEST_ID), "requested_total": 671}


class TestGetPayoutOreRounding:
  async def test_returns_the_remainder_when_the_payout_equals_the_requested_kronor(self, world: World) -> None:
    await world.invoice(671, await world.voucher(671.25))
    assert await get_payout_ore_rounding(world.session, world.company, REQUEST, 671) == {"rounding": 0.25, "invoiceCount": 1}

  async def test_returns_0_without_querying_when_the_payout_is_not_the_requested_total(self, world: World) -> None:
    await world.invoice(671, await world.voucher(671.25))
    # No lookup runs: a request id that does not exist answers the same.
    assert await get_payout_ore_rounding(world.session, world.company, {"id": str(uuid4()), "requested_total": 671}, 600) == {
      "rounding": 0,
      "invoiceCount": 0,
    }
    assert await get_payout_ore_rounding(world.session, world.company, REQUEST, 600) == {"rounding": 0, "invoiceCount": 0}

  async def test_returns_0_when_the_items_do_not_add_up_to_the_header(self, world: World) -> None:
    await world.invoice(600, await world.voucher(600.5))
    assert await get_payout_ore_rounding(world.session, world.company, REQUEST, 671) == {"rounding": 0, "invoiceCount": 0}

  async def test_returns_0_when_the_begaran_is_not_attributable(self, world: World) -> None:
    await world.invoice(671, await world.voucher(671, status="reversed"))
    assert await get_payout_ore_rounding(world.session, world.company, REQUEST, 671) == {"rounding": 0, "invoiceCount": 0}


ORE_ROUNDING_URL = f"/rot-rut/payout-requests/{REQUEST_ID}/ore-rounding"


class TestPayoutOreRoundingRoute:
  """GET /rot-rut/payout-requests/{id}/ore-rounding (invoicing gate): the read RotRutPayoutMatchDialog ran over
  supabase-js, through the API with the begäran's requested_total read from the active company."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, world: World) -> None:
    assert (await anonymous(app, "GET", f"{ORE_ROUNDING_URL}?paid_amount=671")).status_code == 401

  async def test_returns_the_remainder_for_a_payout_settling_the_begaran_in_full(self, client: httpx.AsyncClient, world: World) -> None:
    await world.invoice(671, await world.voucher(671.25))
    res = await client.get(ORE_ROUNDING_URL, params={"paid_amount": "671"})
    assert res.status_code == 200
    assert res.json() == {"data": {"rounding": 0.25, "invoiceCount": 1}}

  async def test_returns_0_for_a_partial_payout(self, client: httpx.AsyncClient, world: World) -> None:
    await world.invoice(671, await world.voucher(671.25))
    res = await client.get(ORE_ROUNDING_URL, params={"paid_amount": "600"})
    assert res.json() == {"data": {"rounding": 0, "invoiceCount": 0}}

  async def test_returns_400_for_an_amount_that_is_not_a_number(self, client: httpx.AsyncClient, world: World) -> None:
    res = await client.get(ORE_ROUNDING_URL, params={"paid_amount": "abc"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

  @pytest.mark.parametrize("request_id", ["not-a-uuid", "71111111-1111-4111-8111-111111111111"])
  async def test_returns_404_for_an_unknown_begaran(self, client: httpx.AsyncClient, world: World, request_id: str) -> None:
    res = await client.get(f"/rot-rut/payout-requests/{request_id}/ore-rounding", params={"paid_amount": "671"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ROT_RUT_REQUEST_NOT_FOUND"

  async def test_does_not_read_another_companys_begaran(self, client: httpx.AsyncClient, session: AsyncSession, world: World, other_user: User) -> None:
    other = await make_company(session, other_user)
    async with replica(session):
      await session.execute(text("UPDATE rot_rut_payout_requests SET company_id = :c WHERE id = :id"), {"c": other, "id": REQUEST_ID})
    res = await client.get(ORE_ROUNDING_URL, params={"paid_amount": "671"})
    assert res.status_code == 404
