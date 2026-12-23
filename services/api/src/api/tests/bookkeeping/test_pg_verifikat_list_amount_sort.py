"""Port of tests/pg/verifikat-list-amount-sort.pg.test.ts: the verifikat list sorted by Belopp (20261125130100).

- The one SQL body of the Belopp rule (verifikat_display_amounts, the join both list RPCs rank by) gives every voucher
  shape the amount the list shows (voucher_display_amount).
- list_verifikat_by_amount orders exactly as the direct list query would by that amount, pages disjointly and counts
  every page's total.
- It applies the list's filters one for one (period, status, drafts, dates, series, every search reading, hidden pairs,
  folded corrections).
- Another company's verifikat are never returned, and the caller must be a member of the company asked for.

Dropped: "is callable by neither anon nor authenticated" and "is not executable by anon" (a Python function has no
EXECUTE grants, PLAN 4.1 step 4).
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping.verifikat_list_rpc import _CASH, _DISPLAY_AMOUNT, VerifikatPageResult, list_verifikat_by_amount
from api.bookkeeping.verifikat_search import read_verifikat_query_search, verifikat_search_params
from api.bookkeeping.voucher_display_amount import voucher_display_amount
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_cash_account,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  seed_company,
)
from api.tests.fixtures.shown_amount_order import order_by_shown_amount, shown_amounts
from api.tests.fixtures.voucher_display_amount_shapes import VOUCHER_SHAPES, ShapeLine, VoucherShape
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BY_AMOUNT_DESC = ("display_amount.desc", "voucher_series.desc", "voucher_number.desc", "id.desc")


async def display_amounts(session: AsyncSession, company_id: UUID, ids: Sequence[UUID]) -> dict[UUID, Decimal]:
  """verifikat_display_amounts(p_company_id, p_entry_ids): the join the list RPCs rank by, over the given ids."""
  rows = await session.execute(
    text(f"WITH {_CASH}, matching AS (SELECT unnest(CAST(:ids AS uuid[])) AS id) SELECT m.id, a.display_amount FROM matching m {_DISPLAY_AMOUNT}"),
    {"c": company_id, "ids": list(ids)},
  )
  return {row.id: row.display_amount for row in rows if row.display_amount is not None}


async def list_as(session: AsyncSession, user_id: UUID, company_id: UUID, **params: Any) -> VerifikatPageResult:
  async with as_user(session, user_id):
    return await list_verifikat_by_amount(session, company_id, **params)


def ids_of(result: VerifikatPageResult) -> list[UUID]:
  assert result["ok"] is True, result
  return [UUID(i) for i in result["ids"]]


def search_for(search: str, period_id: UUID | None) -> dict[str, Any]:
  """The search parameters the route sends for a needle."""
  return verifikat_search_params(search, read_verifikat_query_search(search, period_id=str(period_id) if period_id else None))


async def post(
  session: AsyncSession,
  s: Seeded,
  number: int,
  day: str,
  description: str,
  lines: Sequence[ShapeLine],
  *,
  series: str = "A",
  source_type: str = "manual",
  period_id: UUID | None = None,
  is_reversed: bool = False,
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
) -> UUID:
  common: dict[str, Any] = {"voucher_series": series, "entry_date": date.fromisoformat(day), "description": description, "source_type": source_type}
  entry_id = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=number,
    fiscal_period_id=period_id,
    reverses_id=reverses_id,
    correction_of_id=correction_of_id,
    lines=[Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in lines],
    **common,
  )
  if is_reversed:
    await set_status(session, entry_id, "reversed")
  return entry_id


async def set_status(session: AsyncSession, entry_id: UUID, status: str) -> None:
  await session.execute(text("UPDATE journal_entries SET status = :status WHERE id = :id"), {"status": status, "id": entry_id})


class TestVerifikatDisplayAmounts:
  async def test_gives_every_voucher_shape_the_amount_the_list_shows(self, session: AsyncSession) -> None:
    # One company per set of extra cash ledgers: a cash account on 1686 makes that ledger a money account for every
    # voucher of its company.
    groups: dict[frozenset[str], list[VoucherShape]] = defaultdict(list)
    for shape in VOUCHER_SHAPES:
      groups[shape.extra_money_accounts].append(shape)

    from_sql: dict[str, Decimal | None] = {}
    for ledgers, shapes in groups.items():
      s = await seed_company(session)
      for ledger in sorted(ledgers):
        await insert_cash_account(session, s.company_id, ledger)
      entries: dict[UUID, str] = {}
      for number, shape in enumerate(shapes, start=1):
        # A bank_transaction voucher needs its bank row; the rule reads the source type only to tell an opening
        # balance apart.
        source_type = "manual" if shape.source_type == "bank_transaction" else shape.source_type
        entries[await post(session, s, number, "2026-06-01", shape.name, shape.lines, source_type=source_type)] = shape.name
      amounts = await display_amounts(session, s.company_id, list(entries))
      from_sql |= {name: amounts.get(entry_id) for entry_id, name in entries.items()}

    helper = {
      shape.name: voucher_display_amount(
        {
          "source_type": shape.source_type,
          "lines": [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in shape.lines],
        },
        shape.extra_money_accounts,
      ).amount
      for shape in VOUCHER_SHAPES
    }
    assert len(from_sql) == len(VOUCHER_SHAPES)
    assert from_sql == {shape.name: shape.expected.amount for shape in VOUCHER_SHAPES}
    assert from_sql == helper

  async def test_answers_0_for_a_verifikat_without_lines_like_the_helper(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    empty = await insert_draft_journal_entry(session, s)
    assert await display_amounts(session, s.company_id, [empty]) == {empty: 0}

  async def test_answers_only_for_the_given_companys_verifikat(self, session: AsyncSession) -> None:
    own = await seed_company(session)
    other = await seed_company(session)
    foreign = await post(session, other, 1, "2026-03-01", "Annans", (("5010", 900, 0), ("1930", 0, 900)))
    assert await display_amounts(session, own.company_id, [foreign]) == {}
    assert await display_amounts(session, other.company_id, [foreign]) == {foreign: 900}


class World:
  """The company of the TS's beforeAll, its verifikat by name, and another company whose verifikat matches every
  filter and search below."""

  def __init__(self, s: Seeded, other: Seeded, y2025: UUID) -> None:
    self.s = s
    self.other = other
    self.y2026 = s.fiscal_period_id
    self.y2025 = y2025
    self.v: dict[str, UUID] = {}


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  s = await seed_company(session)
  y2025 = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  # A payment provider's balance: 1686 is a money account of this company.
  await insert_cash_account(session, s.company_id, "1686")
  w = World(s, await seed_company(session), y2025)
  v = w.v

  # Belopp 900 (the bank line), omslutning 900.
  v["rent"] = await post(session, s, 1, "2026-03-01", "Hyra mars", (("5010", 900, 0), ("1930", 0, 900)))
  # Belopp 200 (the 1686 line), omslutning 250: the sort follows the 200.
  v["provider"] = await post(session, s, 2, "2026-03-02", "Programvara", (("2645", 50, 0), ("2614", 0, 50), ("6540", 200, 0), ("1686", 0, 200)))
  # Belopp 300, no money line.
  v["fuel"] = await post(session, s, 1, "2026-04-01", "Bensin", (("5611", 300, 0), ("2440", 0, 300)), series="B")
  # Belopp 23 000 (net pay), omslutning 39 426.
  salary = (("7010", 30000, 0), ("7510", 9426, 0), ("2710", 0, 7000), ("2731", 0, 9426), ("1930", 0, 23000))
  v["salary"] = await post(session, s, 3, "2026-04-15", "Lön april", salary)
  # Same Belopp as rent: the voucher tiebreak orders them.
  v["rent_april"] = await post(session, s, 4, "2026-04-01", "Hyra april", (("5010", 900, 0), ("1930", 0, 900)))
  # The earlier year.
  v["old"] = await post(session, s, 1, "2025-06-01", "Gammal HYRA", (("5010", 500, 0), ("1930", 0, 500)), period_id=y2025)
  # A corrected group: the original (reversed), its storno and the correction.
  v["wrong"] = await post(session, s, 5, "2026-02-01", "Fel konto", (("5410", 700, 0), ("1930", 0, 700)), is_reversed=True)
  v["wrong_storno"] = await post(session, s, 6, "2026-02-02", "Makulering", (("1930", 700, 0), ("5410", 0, 700)), source_type="storno", reverses_id=v["wrong"])
  v["corrected"] = await post(
    session, s, 7, "2026-02-02", "Rättelse", (("5460", 700, 0), ("1930", 0, 700)), source_type="correction", correction_of_id=v["wrong"]
  )
  # A pure storno pair: nothing corrected it.
  v["voided"] = await post(session, s, 8, "2026-02-10", "Dubblett", (("6110", 120, 0), ("1930", 0, 120)), is_reversed=True)
  v["voided_storno"] = await post(
    session, s, 9, "2026-02-11", "Makulering dubblett", (("1930", 120, 0), ("6110", 0, 120)), source_type="storno", reverses_id=v["voided"]
  )
  v["draft"] = await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 1), description="Utkast")
  v["cancelled"] = await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 2), description="Avbruten")
  await set_status(session, v["cancelled"], "cancelled")

  v["foreign"] = await post(session, w.other, 1, "2026-03-01", "Hyra mars", (("5010", 900, 0), ("1930", 0, 900)))
  return w


class TestListVerifikatByAmount:
  async def listed(self, session: AsyncSession, w: World, **params: Any) -> list[UUID]:
    return ids_of(await list_as(session, w.s.user_id, w.s.company_id, **{"order": BY_AMOUNT_DESC, **params}))

  async def test_orders_exactly_as_the_direct_list_query_would_by_the_amount_on_screen_page_by_page(self, session: AsyncSession, world: World) -> None:
    s, v = world.s, world.v
    # The direct query's scope, ordered as the route sent it before: the amount (from the helper the Belopp column
    # renders), the voucher tiebreak in the last key's direction, then the id.
    async with as_user(session, s.user_id):
      scope = await session.execute(
        text("SELECT id FROM journal_entries WHERE company_id = :c AND status <> 'cancelled' AND status <> 'draft'"), {"c": s.company_id}
      )
      in_scope = [str(entry_id) for entry_id in scope.scalars()]
    direct = [UUID(i) for i in await order_by_shown_amount(session, in_scope, await shown_amounts(session, s.user_id, s.company_id), BY_AMOUNT_DESC)]

    paged: list[UUID] = []
    for offset in range(0, len(direct) + 2, 2):
      page = await list_as(session, s.user_id, s.company_id, exclude_draft=True, order=BY_AMOUNT_DESC, limit=2, offset=offset)
      paged.extend(ids_of(page))
      assert page["total_count"] == len(direct)
    assert paged == direct
    # The numbers on screen, not the omslutning: 23 000 first, 200 below 300.
    assert paged[0] == v["salary"]
    assert paged.index(v["fuel"]) < paged.index(v["provider"])
    # Equal amounts: the later voucher number first, as the tiebreak says.
    assert paged.index(v["rent_april"]) < paged.index(v["rent"])

  async def test_orders_ascending_and_by_a_stacked_sort_as_the_direct_query_would(self, session: AsyncSession, world: World) -> None:
    v = world.v
    tiebreak = ("voucher_series.asc", "voucher_number.asc", "id.asc")
    asc = await self.listed(session, world, period_id=str(world.y2026), exclude_draft=True, order=("display_amount.asc", *tiebreak))
    assert asc[:2] == [v["voided"], v["voided_storno"]]
    assert asc[-1] == v["salary"]

    # date_desc, total_asc: the date first, the amount inside a day.
    stacked = await self.listed(session, world, period_id=str(world.y2026), exclude_draft=True, order=("entry_date.desc", "display_amount.asc", *tiebreak))
    assert [i for i in stacked if i in (v["wrong_storno"], v["corrected"])] == [v["wrong_storno"], v["corrected"]]
    assert stacked[0] == v["salary"]

  async def test_narrows_by_fiscal_year_explicit_status_drafts_dates_and_series(self, session: AsyncSession, world: World) -> None:
    v = world.v
    assert await self.listed(session, world, period_id=str(world.y2025)) == [v["old"]]

    # Drafts are left out only when asked; cancelled only when named.
    with_drafts = await self.listed(session, world, period_id=str(world.y2026))
    assert v["draft"] in with_drafts
    assert v["cancelled"] not in with_drafts
    assert v["draft"] not in await self.listed(session, world, period_id=str(world.y2026), exclude_draft=True)
    assert await self.listed(session, world, status="cancelled", exclude_draft=True) == [v["cancelled"]]
    assert set(await self.listed(session, world, status="reversed")) == {v["wrong"], v["voided"]}

    assert await self.listed(session, world, date_from="2026-03-01", date_to="2026-03-31") == [v["rent"], v["provider"]]
    assert await self.listed(session, world, series="B") == [v["fuel"]]

  async def test_reads_every_search_reading_as_an_arm_next_to_the_text_as_the_direct_query_does(self, session: AsyncSession, world: World) -> None:
    v, y2026 = world.v, world.y2026

    async def found(search: str, period_id: UUID | None = None) -> list[UUID]:
      period = str(period_id) if period_id else None
      return await self.listed(session, world, exclude_draft=True, period_id=period, **search_for(search, period_id))

    # Text, case-insensitive, and both years without a period.
    assert await found("hyra") == [v["rent_april"], v["rent"], v["old"]]
    # PostgREST reads * as % in the direct query's pattern.
    assert await found("h*ra") == [v["rent_april"], v["rent"], v["old"]]
    # A LIKE wildcard typed is a literal.
    assert await found("hyr_") == []
    # A voucher label: series + number.
    assert await found("B1", y2026) == [v["fuel"]]
    # An account: a line on 2440.
    assert await found("2440") == [v["fuel"]]
    # An amount, read inside a fiscal period only: a line of 200.
    assert await found("200", y2026) == [v["provider"]]
    assert await found("200") == []
    # A bokföringsdatum, and a month.
    assert await found("2026-04-15") == [v["salary"]]
    assert await found("2026-04") == [v["salary"], v["rent_april"], v["fuel"]]

  async def test_hides_every_makulerad_pair_or_folds_only_the_corrected_group_as_the_direct_query_does(self, session: AsyncSession, world: World) -> None:
    v = world.v
    base: dict[str, Any] = {"period_id": str(world.y2026), "exclude_draft": True}
    everything = await self.listed(session, world, **base)
    assert {v["wrong"], v["wrong_storno"], v["corrected"], v["voided"], v["voided_storno"]} <= set(everything)

    hidden = await self.listed(session, world, **base, hide_reversed=True)
    assert v["corrected"] in hidden
    assert not {v["wrong"], v["wrong_storno"], v["voided"], v["voided_storno"]} & set(hidden)

    # The fold: the corrected original and its storno go, the storno nothing corrected stays with its original (#3149).
    folded = await self.listed(session, world, **base, collapse_corrections=True)
    assert {v["corrected"], v["voided"], v["voided_storno"]} <= set(folded)
    assert not {v["wrong"], v["wrong_storno"]} & set(folded)
    assert len(folded) == len(everything) - 2

  async def test_never_returns_another_companys_verifikat_and_refuses_a_company_the_caller_is_no_member_of(self, session: AsyncSession, world: World) -> None:
    v, other = world.v, world.other
    params: dict[str, Any] = {"order": BY_AMOUNT_DESC, "date_from": "2026-03-01", "date_to": "2026-03-01", **search_for("Hyra mars", None)}
    assert await self.listed(session, world, **params) == [v["rent"]]

    refused = await list_as(session, world.s.user_id, other.company_id, **params)
    assert refused == {"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_FORBIDDEN"}
    # Its own member sees it.
    assert ids_of(await list_as(session, other.user_id, other.company_id, **params)) == [v["foreign"]]

  async def test_refuses_an_order_token_outside_the_allowlist_and_clamps_the_page_size(self, session: AsyncSession, world: World) -> None:
    refused = await list_as(session, world.s.user_id, world.s.company_id, order=("display_amount desc; select 1",))
    assert refused == {"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_INVALID_ORDER"}
    assert len(await self.listed(session, world, limit=0)) == 1
