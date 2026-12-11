"""The verifikat list's Belopp-sort judge (tests/pg/shown-amount-order.ts, platform.knowledge.09). Accounted has no test
of its own for it; these pin the contract the verifikat-list amount-sort and missing-underlag tests rely on.
"""

from datetime import date
from decimal import Decimal

import pytest
from api.tests.fixtures.pg import Line, insert_cash_account, insert_posted_journal_entry, seed_company
from api.tests.fixtures.shown_amount_order import order_by_shown_amount, shown_amounts
from sqlalchemy.ext.asyncio import AsyncSession


async def _three(session: AsyncSession) -> list[str]:
  seeded = await seed_company(session)
  ids: list[str] = []
  for number, (day, description) in enumerate(((3, "Beta"), (1, "Alfa"), (2, "Gamma")), start=1):
    entry_id = await insert_posted_journal_entry(session, seeded, voucher_number=number, entry_date=date(2026, 6, day), description=description)
    ids.append(str(entry_id))
  return ids


@pytest.mark.asyncio
class TestOrderByShownAmount:
  async def test_sorts_by_the_shown_amount_both_ways(self, session: AsyncSession) -> None:
    a, b, c = await _three(session)
    amounts = {a: Decimal("300"), b: Decimal("100.5"), c: Decimal("200")}
    assert await order_by_shown_amount(session, [a, b, c], amounts, ["display_amount.asc"]) == [b, c, a]
    assert await order_by_shown_amount(session, [a, b, c], amounts, ["display_amount.desc"]) == [a, c, b]

  async def test_ties_fall_to_the_next_token_then_the_id(self, session: AsyncSession) -> None:
    a, b, c = await _three(session)
    same = dict.fromkeys((a, b, c), Decimal("100"))
    assert await order_by_shown_amount(session, [a, b, c], same, ["display_amount.desc", "entry_date.asc"]) == [b, c, a]
    assert await order_by_shown_amount(session, [a, b, c], same, ["display_amount.asc"]) == sorted([a, b, c])

  async def test_orders_by_the_verifikat_columns(self, session: AsyncSession) -> None:
    a, b, c = await _three(session)
    amounts = dict.fromkeys((a, b, c), Decimal(0))
    assert await order_by_shown_amount(session, [a, b, c], amounts, ["description.desc"]) == [c, a, b]
    assert await order_by_shown_amount(session, [a, b, c], amounts, ["voucher_series.asc", "voucher_number.desc"]) == [c, b, a]

  @pytest.mark.parametrize("token", ["amount.asc", "display_amount", "display_amount.up", "id;drop.asc"])
  async def test_an_unknown_token_is_refused(self, session: AsyncSession, token: str) -> None:
    with pytest.raises(ValueError, match=f"unknown order token {token}"):
      await order_by_shown_amount(session, [], {}, [token])

  async def test_an_id_without_a_shown_amount_is_refused(self, session: AsyncSession) -> None:
    a, b, _ = await _three(session)
    with pytest.raises(ValueError, match=f"no shown amount for {b}"):
      await order_by_shown_amount(session, [a, b], {a: Decimal(1)}, ["display_amount.asc"])


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.bookkeeping.voucher_display_amount.voucher_display_amount")
class TestShownAmounts:
  async def test_a_payment_shows_its_money_line_and_an_invoice_its_omslutning(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await insert_cash_account(session, seeded.company_id, "1686")
    eu_payment = await insert_posted_journal_entry(
      session,
      seeded,
      voucher_number=1,
      lines=(
        Line("2645", debit_amount="38.5"),
        Line("2614", credit_amount="38.5"),
        Line("5420", debit_amount=154),
        Line("1686", credit_amount=154),
      ),
    )
    invoice = await insert_posted_journal_entry(
      session,
      seeded,
      voucher_number=2,
      lines=(Line("1510", debit_amount=1250), Line("3001", credit_amount=1000), Line("2611", credit_amount=250)),
    )
    amounts = await shown_amounts(session, seeded.user_id, seeded.company_id)
    assert amounts == {str(eu_payment): Decimal(154), str(invoice): Decimal(1250)}
