"""GET /extensions/ext/invoice-inbox/transaction-candidates: the TransactionMatchPicker's transactions select
(purchasing.web.03), which Accounted ran through supabase-js. No TS test covered the query; these pin its filter,
order, limits and search against real rows."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.tests.banking.conftest import insert_transaction
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_posted_journal_entry, insert_user, seed_company
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PATH = "/transaction-candidates"


async def get(session: AsyncSession, s: Seeded, query: dict[str, str] | None = None) -> Any:
  ctx, _, _ = make_ctx(session, s.company_id, s.user_id)
  return await route("GET", PATH)(make_request("GET", PATH, query=query), ctx)


class TestTransactionCandidates:
  async def test_returns_401_without_a_context(self) -> None:
    assert (await route("GET", PATH)(make_request("GET", PATH), None)).status_code == 401

  async def test_lists_the_uncategorised_rows_newest_first_with_the_picker_columns(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    older = await insert_transaction(session, s.company_id, s.user_id, tx_date=date(2026, 3, 1), amount=Decimal("-750.50"))
    newer = await insert_transaction(
      session,
      s.company_id,
      s.user_id,
      tx_date=date(2026, 4, 1),
      amount=Decimal(-100),
      currency="EUR",
      amount_sek=Decimal("-1150.00"),
      exchange_rate=Decimal("11.5"),
      merchant_name="Acme GmbH",
    )
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, lines=[Line("6212", 100, 0), Line("1930", 0, 100)])
    await insert_transaction(session, s.company_id, s.user_id, tx_date=date(2026, 5, 1), amount=-100, journal_entry_id=entry)

    response = await get(session, s)

    assert response.status_code == 200
    rows = body_of(response)["data"]
    assert [r["id"] for r in rows] == [str(newer), str(older)]
    assert rows[0] == {
      "id": str(newer),
      "date": "2026-04-01",
      "description": "Kortköp",
      "merchant_name": "Acme GmbH",
      "amount": -100,
      "currency": "EUR",
      "amount_sek": -1150,
      "exchange_rate": 11.5,
    }
    assert rows[1]["amount"] == -750.5

  async def test_leaves_out_another_companys_transactions(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other_user = await insert_user(session)
    other = await insert_company(session, other_user)
    await insert_transaction(session, other, other_user)
    mine = await insert_transaction(session, s.company_id, s.user_id)

    rows = body_of(await get(session, s))["data"]

    assert [r["id"] for r in rows] == [str(mine)]

  async def test_search_matches_description_or_merchant_name_case_insensitively(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    by_description = await insert_transaction(session, s.company_id, s.user_id, description="ACME AB faktura 12", tx_date=date(2026, 3, 2))
    by_merchant = await insert_transaction(session, s.company_id, s.user_id, description="Kortköp", merchant_name="Acme", tx_date=date(2026, 3, 1))
    await insert_transaction(session, s.company_id, s.user_id, description="Telia")

    rows = body_of(await get(session, s, {"search": "acme"}))["data"]

    assert [r["id"] for r in rows] == [str(by_description), str(by_merchant)]

  async def test_search_reads_an_asterisk_as_a_wildcard_like_postgrest(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    spanning = await insert_transaction(session, s.company_id, s.user_id, description="Acme Sverige AB", tx_date=date(2026, 3, 2))
    literal = await insert_transaction(session, s.company_id, s.user_id, description="acme*ab", tx_date=date(2026, 3, 1))
    await insert_transaction(session, s.company_id, s.user_id, description="AB Acme")

    rows = body_of(await get(session, s, {"search": "acme*ab"}))["data"]

    assert [r["id"] for r in rows] == [str(spanning), str(literal)]

  async def test_caps_the_suggestions_at_300_and_a_search_at_100(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(
      text(
        """INSERT INTO transactions (user_id, company_id, date, description, amount, currency)
           SELECT :u, :c, DATE '2026-01-01' + (g % 200), 'Kortköp', -10, 'SEK' FROM generate_series(1, 301) g"""
      ),
      {"u": s.user_id, "c": s.company_id},
    )

    assert len(body_of(await get(session, s))["data"]) == 300
    assert len(body_of(await get(session, s, {"search": "kortk"}))["data"]) == 100
