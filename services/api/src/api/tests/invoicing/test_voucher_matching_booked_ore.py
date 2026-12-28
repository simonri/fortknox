"""src/lib/invoices/__tests__/voucher-matching-booked-ore.test.ts (8, invoicing.delta.13): the pre-stage link validator on a
SEK customer invoice whose own verifikat booked the öresavrundning (1510 at the rounded "Att betala", the öre on 3740). The
voucher that clears what 1510 carries settles the invoice in full, as link_invoice_to_voucher settles it.

The TS queued document_carried_sek's answer; here the invoice's own verifikat carries it, and every case is judged by the
RPC as well (LinkWorld.judge). All amounts are synthetic."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.documents import carried_sek as document_ledger
from api.invoices.voucher_matching import validate_voucher_for_invoice_link
from api.models.user import User
from api.tests.invoicing.test_voucher_matching import failing
from api.tests.invoicing.voucher_link_world import LinkWorld, refusal, settlement
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class World(LinkWorld):
  period: UUID

  async def owing(self, remaining: float, carries: float | None) -> dict[str, Any]:
    """An invoice of `remaining` whose issue verifikat left `carries` on 1510 (None: it has no verifikat)."""
    if carries is None:
      return await self.invoice(remaining)
    on_1510, sale = Decimal(str(carries)), Decimal(str(remaining))
    ore = on_1510 - sale
    lines = [("1510", on_1510, 0), ("3001", 0, sale)]
    if ore:
      lines.append(("3740", max(-ore, Decimal(0)), max(ore, Decimal(0))))
    issue, _ = await insert_entry(self.session, self.company, self.user.id, self.period, lines, source_type="invoice_created")
    return await self.invoice(remaining, journal_entry_id=issue)

  async def payment(self, amount: float) -> UUID:
    """A payment booked by hand that clears `amount` off 1510."""
    paid = Decimal(str(amount))
    entry, _ = await insert_entry(self.session, self.company, self.user.id, self.period, [("1930", paid, 0), ("1510", 0, paid)], entry_date=date(2026, 3, 20))
    return entry


@pytest_asyncio.fixture
async def w(session: AsyncSession, company: UUID, user: User) -> World:
  world = World(session, company, user)
  world.period = await insert_period(session, company, user.id)
  return world


@pytest.fixture
def carried_reads(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
  reads: list[UUID] = []
  real = document_ledger.document_carried_sek

  async def spy(session: AsyncSession, company_id: UUID, side: str, document_id: UUID) -> dict[str, Any]:
    reads.append(document_id)
    return await real(session, company_id, side, document_id)

  monkeypatch.setattr(document_ledger, "document_carried_sek", spy)
  return reads


class TestTheIssueVerifikatBookedTheOresavrundning:
  async def test_rounded_up_1000_clears_what_1510_carries_and_settles_999_75_in_full(self, w: World) -> None:
    result = await w.judge(await w.owing(999.75, 1000), await w.payment(1000))
    assert settlement(result) == (True, 999.75, 0, True, 0)

  async def test_rounded_down_1000_clears_what_1510_carries_and_settles_1000_40_in_full(self, w: World) -> None:
    result = await w.judge(await w.owing(1000.4, 1000), await w.payment(1000))
    assert settlement(result) == (True, 1000.4, 0, True, 0)

  async def test_a_stated_share_of_the_rounded_amount_settles_in_full(self, w: World) -> None:
    result = await w.judge(await w.owing(999.75, 1000), await w.payment(1000), 1000)
    assert settlement(result) == (True, 999.75, 0, True, 0)

  async def test_a_voucher_with_other_than_what_1510_carries_left_is_judged_on_the_remainder(self, w: World) -> None:
    # A share of the remainder off a voucher of 999,80: accepted, 0,05 left on it.
    share = await w.judge(await w.owing(999.75, 1000), await w.payment(999.8), 999.75)
    assert settlement(share) == (True, 999.75, 0, True, 0.05)
    # More left than 1510 carries and no share: nothing is split on a guess.
    more = await w.judge(await w.owing(1000.4, 1000), await w.payment(1500))
    assert refusal(more) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ar_credit": 1500, "remaining": 1000.4})

  async def test_a_part_payment_links_as_before(self, w: World) -> None:
    result = await w.judge(await w.owing(1000.4, 1000), await w.payment(400))
    assert settlement(result) == (True, 400, 600.4, False, 0)

  async def test_an_invoice_whose_1510_carries_the_remainder_still_refuses_the_rounded_payment(self, w: World) -> None:
    result = await w.judge(await w.owing(999.75, 999.75), await w.payment(1000))
    assert refusal(result) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"ar_credit": 1000, "remaining": 999.75})

  async def test_a_failed_carried_read_judges_the_link_on_the_remainder(self, w: World, carried_reads: list[UUID], monkeypatch: pytest.MonkeyPatch) -> None:
    invoice, entry = await w.owing(999.75, 1000), await w.payment(1000)
    failing(w.session, monkeypatch, "AS registration")
    result = await validate_voucher_for_invoice_link(w.session, w.company, invoice, str(entry))
    assert carried_reads == [invoice["id"]]
    assert (result.ok, result.code) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")

  async def test_an_invoice_without_a_verifikat_or_a_whole_krona_remainder_costs_no_carried_read(self, w: World, carried_reads: list[UUID]) -> None:
    entry = str(await w.payment(1000))
    unbooked = await validate_voucher_for_invoice_link(w.session, w.company, await w.owing(999.75, None), entry)
    assert (unbooked.ok, unbooked.code) == (False, "LINK_VOUCHER_AMOUNT_EXCEEDS_REMAINING")
    whole = await validate_voucher_for_invoice_link(w.session, w.company, await w.owing(1000, 1000), entry)
    assert (whole.ok, whole.payment_amount, whole.is_fully_paid) == (True, 1000, True)
    assert carried_reads == []
