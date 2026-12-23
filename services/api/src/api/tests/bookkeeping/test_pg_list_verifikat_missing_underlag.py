"""Port of tests/pg/list-verifikat-missing-underlag.pg.test.ts (20261023001000, crm#1390): the verifikat list's "saknar
underlag" filter resolved, sorted and paged in one statement.

- The set is the verifikat_without_documents set (all years, no filters).
- The list's filters narrow it: fiscal year, series, date range, the description search and a voucher label matching
  series + number.
- total_count spans every page, and consecutive pages are disjoint and complete in the requested order.
- An amount sort orders by the amount the list shows (voucher_display_amount) with the list's other keys, for every sort
  and filter the list sends.
- The order allowlist refuses anything else, and the tenant guard refuses a company the caller is no member of; another
  company's verifikat and cash accounts never reach an amount sort.
- A document or a waiver of another company backs nothing, in both functions (20261023093920, 20261023093930).

Both functions are Python ports (api.bookkeeping.verifikat_list_rpc, verifikat_without_documents); a member's call runs
as_user, the TS's pool calls without a signed-in user.

Dropped: "is not executable by anon" (a Python function has no EXECUTE grants, PLAN 4.1 step 4).
"""

import inspect
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import verifikat_list_rpc
from api.bookkeeping.missing_underlag import JournalListSortKey, missing_underlag_order, order_tokens
from api.bookkeeping.verifikat_list_rpc import VerifikatPageResult, list_verifikat_missing_underlag
from api.bookkeeping.verifikat_without_documents import verifikat_without_documents
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_cash_account,
  insert_document,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  scalar,
  seed_company,
)
from api.tests.fixtures.shown_amount_order import order_by_shown_amount, shown_amounts
from api.tests.fixtures.voucher_display_amount_shapes import VOUCHER_SHAPES, ShapeLine
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FORBIDDEN = {"ok": False, "code": "LIST_VERIFIKAT_MISSING_UNDERLAG_FORBIDDEN"}


async def missing(session: AsyncSession, company_id: UUID, **params: Any) -> VerifikatPageResult:
  return await list_verifikat_missing_underlag(session, company_id, **{"limit": 1000, **params})


async def missing_as(session: AsyncSession, user_id: UUID, company_id: UUID, **params: Any) -> VerifikatPageResult:
  """As the company's member, the way the list calls it."""
  async with as_user(session, user_id):
    return await missing(session, company_id, **params)


def ids_of(result: VerifikatPageResult) -> list[UUID]:
  assert result["ok"] is True, result
  return [UUID(i) for i in result["ids"]]


def sort_tokens(*sort: JournalListSortKey) -> list[str]:
  """The order tokens for a sort stack, as the list route sends them."""
  return order_tokens(missing_underlag_order(sort, None))


async def badge_set(session: AsyncSession, company_id: UUID) -> tuple[int, set[UUID]]:
  result: Any = await verifikat_without_documents(session, company_id, None, 0, 100, 0)
  assert result["ok"] is True
  return result["total_count"], {UUID(str(v["journal_entry_id"])) for v in result["verifikat"]}


async def waive(session: AsyncSession, entry_id: UUID, s: Seeded, reason: str) -> None:
  await session.execute(
    text("INSERT INTO journal_entry_no_doc_required (journal_entry_id, company_id, user_id, reason) VALUES (:e, :c, :u, :r)"),
    {"e": entry_id, "c": s.company_id, "u": s.user_id, "r": reason},
  )


def to_lines(lines: Sequence[ShapeLine]) -> list[Line]:
  return [Line(account, debit_amount=debit, credit_amount=credit) for account, debit, credit in lines]


def purchase(amount: int) -> tuple[ShapeLine, ...]:
  return (("5410", amount, 0), ("1930", 0, amount))


async def post(
  session: AsyncSession,
  s: Seeded,
  number: int,
  day: str,
  description: str,
  lines: Sequence[ShapeLine],
  *,
  series: str = "A",
  period_id: UUID | None = None,
  source_type: str = "manual",
) -> UUID:
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=number,
    voucher_series=series,
    fiscal_period_id=period_id,
    entry_date=date.fromisoformat(day),
    description=description,
    source_type=source_type,
    lines=to_lines(lines),
  )


async def add_2025(session: AsyncSession, s: Seeded) -> UUID:
  return await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")


@dataclass(frozen=True, slots=True)
class World:
  s: Seeded
  period_2025: UUID
  # Missing underlag (manual, no document, no waiver):
  a1: UUID  # 2026-03-01, A1, 100 kr
  a2: UUID  # 2026-03-02, A2, 900 kr
  b1: UUID  # 2026-04-01, B1, 300 kr
  old1: UUID  # 2025-06-01, A1 of the earlier year, 500 kr
  # Documented, waived, a source type that needs no document, a draft, and another company's undocumented entry.
  excluded: tuple[UUID, ...]


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  s = await seed_company(session)
  period_2025 = await add_2025(session, s)
  a1 = await post(session, s, 1, "2026-03-01", "Kontorsmaterial", purchase(100))
  a2 = await post(session, s, 2, "2026-03-02", "Hyra mars", purchase(900))
  b1 = await post(session, s, 1, "2026-04-01", "Bensin", purchase(300), series="B")
  old1 = await post(session, s, 1, "2025-06-01", "Gammal HYRA", purchase(500), period_id=period_2025)

  with_doc = await post(session, s, 3, "2026-05-01", "Med kvitto", purchase(200))
  await insert_document(session, s, with_doc)
  waived = await post(session, s, 4, "2026-05-02", "Intern flytt", purchase(250))
  await waive(session, waived, s, "internal transfer")
  doc_exempt = await post(session, s, 5, "2026-05-03", "Faktura", purchase(400), source_type="invoice_created")
  draft = await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 4), description="Utkast")
  await insert_balanced_lines(session, draft, 50)
  foreign = await post(session, await seed_company(session), 1, "2026-03-01", "Hyra mars", purchase(900))
  return World(s, period_2025, a1, a2, b1, old1, (with_doc, waived, doc_exempt, draft, foreign))


class TestListVerifikatMissingUnderlag:
  async def test_is_the_verifikat_without_documents_set_across_all_years(self, session: AsyncSession, world: World) -> None:
    res = await missing(session, world.s.company_id)
    total, badge = await badge_set(session, world.s.company_id)
    assert set(ids_of(res)) == badge == {world.a1, world.a2, world.b1, world.old1}
    assert res["total_count"] == total == len(ids_of(res))
    assert not set(ids_of(res)) & set(world.excluded)

  async def test_treats_another_company_s_document_or_waiver_as_no_underlag_in_both_functions(self, session: AsyncSession, world: World) -> None:
    other = await seed_company(session)
    await insert_document(session, other, world.a1)
    await waive(session, world.a2, other, "annat bolag")

    res = await missing(session, world.s.company_id)
    total, badge = await badge_set(session, world.s.company_id)
    assert {world.a1, world.a2} <= set(ids_of(res))
    assert set(ids_of(res)) == badge
    assert (res["total_count"], total) == (4, 4)

  async def test_narrows_by_fiscal_year_series_and_date_range(self, session: AsyncSession, world: World) -> None:
    c = world.s.company_id
    by_year = await missing(session, c, period_id=str(world.s.fiscal_period_id))
    assert set(ids_of(by_year)) == {world.a1, world.a2, world.b1}
    assert by_year["total_count"] == 3
    assert ids_of(await missing(session, c, series="B")) == [world.b1]
    assert set(ids_of(await missing(session, c, date_from="2026-03-01", date_to="2026-03-31"))) == {world.a1, world.a2}

  async def test_searches_the_description_case_insensitively_and_a_voucher_label_by_series_and_number(self, session: AsyncSession, world: World) -> None:
    c = world.s.company_id
    assert set(ids_of(await missing(session, c, search_pattern="%hyra%"))) == {world.a2, world.old1}
    # "A2": no description contains it, the label matches A2 itself. The earlier year has no A2, so exactly one row.
    by_label = await missing(session, c, search_pattern="%A2%", search_voucher_series="A", search_voucher_number=2)
    assert ids_of(by_label) == [world.a2]
    # "A1" recurs once per räkenskapsår: both years' A1, narrowed by year.
    label = {"search_pattern": "%A1%", "search_voucher_series": "A", "search_voucher_number": 1}
    assert set(ids_of(await missing(session, c, **label))) == {world.a1, world.old1}
    assert ids_of(await missing(session, c, period_id=str(world.period_2025), **label)) == [world.old1]

  async def test_orders_as_asked_and_pages_disjointly_with_the_full_total_on_every_page(self, session: AsyncSession, world: World) -> None:
    c = world.s.company_id
    order = ["entry_date.desc", "voucher_series.desc", "voucher_number.desc", "id.desc"]
    pages = [await missing(session, c, order=order, limit=2, offset=offset) for offset in (0, 2, 4)]
    assert [ids_of(p) for p in pages] == [[world.b1, world.a2], [world.a1, world.old1], []]
    assert [p["total_count"] for p in pages] == [4, 4, 4]

    voucher_asc = await missing(session, c, period_id=str(world.s.fiscal_period_id), order=["voucher_series.asc", "voucher_number.asc", "id.asc"])
    assert ids_of(voucher_asc) == [world.a1, world.a2, world.b1]

  async def test_clamps_the_page_size_to_at_least_one_row(self, session: AsyncSession, world: World) -> None:
    res = await missing(session, world.s.company_id, limit=0)
    assert len(ids_of(res)) == 1
    assert res["total_count"] == 4

  async def test_orders_an_amount_sort_by_the_amount_the_list_shows(self, session: AsyncSession, world: World) -> None:
    res = await missing_as(session, world.s.user_id, world.s.company_id, order=["display_amount.desc", "id.desc"])
    assert ids_of(res) == [world.a2, world.old1, world.b1, world.a1]

  async def test_refuses_an_order_token_outside_the_allowlist(self, session: AsyncSession, world: World) -> None:
    res = await missing(session, world.s.company_id, order=["entry_date.desc", "description; drop table x"])
    assert res == {"ok": False, "code": "LIST_VERIFIKAT_MISSING_UNDERLAG_INVALID_ORDER"}

  async def test_refuses_a_company_the_caller_is_no_member_of_answers_the_caller_s_own(self, session: AsyncSession, world: World) -> None:
    other = await seed_company(session)
    assert await missing_as(session, world.s.user_id, other.company_id) == FORBIDDEN
    own = await missing_as(session, world.s.user_id, world.s.company_id)
    assert (own["ok"], own["total_count"]) == (True, 4)


def shape(name: str) -> tuple[ShapeLine, ...]:
  return next(s.lines for s in VOUCHER_SHAPES if s.name == name)


# A reverse-charge payment from a balance on 1687: Belopp 200 where 1687 is a money account of the company, else its
# omslutning, 250.
FROM_1687: tuple[ShapeLine, ...] = (("2645", 50, 0), ("2614", 0, 50), ("6540", 200, 0), ("1687", 0, 200))


@dataclass(frozen=True, slots=True)
class BeloppWorld:
  s: Seeded
  other: Seeded
  # This company's verifikat that lack underlag, by name; its verifikat that do not; the other company's.
  v: dict[str, UUID]
  excluded: tuple[UUID, ...]
  foreign: dict[str, UUID]


@pytest_asyncio.fixture
async def belopp(session: AsyncSession) -> BeloppWorld:
  s = await seed_company(session)
  y2025 = await add_2025(session, s)
  # A payment provider's balance: 1686 is a money account of this company, 1687 of the other company only.
  await insert_cash_account(session, s.company_id, "1686")
  other = await seed_company(session)
  await insert_cash_account(session, other.company_id, "1687")

  # The Belopp differs from the omslutning on most of these, and several share a Belopp, a description or a voucher
  # label, so a sort by the omslutning, by another company's cash accounts or with a broken tiebreak reads in another
  # order.
  rc = shape("reverse-charge bank payment")  # 200, omslutning 450
  v = {
    "rc2026A1": await post(session, s, 1, "2026-03-01", "Programvara", rc),
    # 200 on 1686, omslutning 250
    "provider": await post(session, s, 2, "2026-03-01", "Leverantör", shape("payment from a provider balance kept as a cash account")),
    "rc2026B1": await post(session, s, 1, "2026-03-02", "Programvara", rc, series="B"),
    # 23 000, omslutning 39 426
    "salary": await post(session, s, 3, "2026-04-25", "Lön april", shape("salary payment (net pay left the bank)")),
    # 970, omslutning 1 000
    "card": await post(session, s, 4, "2026-04-30", "Kortutbetalning", shape("card payout (receivable on the opposite side)")),
    # 250
    "accrual": await post(session, s, 5, "2026-05-02", "Periodisering", shape("manual voucher without a money line")),
    # 5 000
    "transfer": await post(session, s, 6, "2026-05-02", "Överföring", shape("transfer between two 19xx accounts")),
    # 0,20, omslutning 0,30
    "ore": await post(session, s, 7, "2026-05-03", "Öresbelopp", shape("öre amounts as numeric strings")),
    # 1687 is no money account of this company: the omslutning, 250.
    "from1687": await post(session, s, 8, "2026-06-01", "Programvara", FROM_1687),
    # The earlier year: the same label as the first, A1, and the same Belopp.
    "rc2025A1": await post(session, s, 1, "2025-03-01", "Programvara", rc, period_id=y2025),
    # 1 250
    "sale2025": await post(session, s, 2, "2025-11-30", "Försäljning", shape("plain sale paid to the bank"), period_id=y2025),
  }

  # Not missing, each with an amount that would top a Belopp sort.
  with_doc = await post(session, s, 9, "2026-06-02", "Programvara med kvitto", purchase(99999))
  await insert_document(session, s, with_doc)
  waived = await post(session, s, 10, "2026-06-03", "Programvara intern", purchase(88888))
  await waive(session, waived, s, "internal transfer")
  invoiced = await post(session, s, 11, "2026-06-04", "Programvara faktura", (("1510", 77777, 0), ("3001", 0, 77777)), source_type="invoice_created")
  draft = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 5), description="Programvara utkast")
  await insert_balanced_lines(session, draft, 66666)

  # The other company: undocumented too, and alike in every filter below.
  foreign = {
    "big": await post(session, other, 1, "2026-03-01", "Programvara", purchase(1000000)),
    "mid": await post(session, other, 2, "2026-03-02", "Programvara", purchase(225)),
    # 1687 is this company's money account: Belopp 200, below the 225.
    "from1687": await post(session, other, 1, "2026-03-02", "Programvara", FROM_1687, series="B"),
  }
  return BeloppWorld(s, other, v, (with_doc, waived, invoiced, draft), foreign)


BELOPP_DESC = ("total", False)


class TestListVerifikatMissingUnderlagSortedByBelopp:
  async def test_orders_every_year_by_the_amount_on_screen_not_the_omslutning_with_the_voucher_and_id_tiebreaks(
    self, session: AsyncSession, belopp: BeloppWorld
  ) -> None:
    v = belopp.v
    res = await missing_as(session, belopp.s.user_id, belopp.s.company_id, order=sort_tokens(BELOPP_DESC))
    ids = ids_of(res)
    assert ids[:4] == [v["salary"], v["transfer"], v["sale2025"], v["card"]]
    # 250: the later voucher number first.
    assert ids[4:6] == [v["from1687"], v["accrual"]]
    # 200: series B before A, A2 before A1, and the two A1 of two years by id.
    assert ids[6:8] == [v["rc2026B1"], v["provider"]]
    assert ids[8:10] == sorted([v["rc2026A1"], v["rc2025A1"]], reverse=True)
    assert ids[10:] == [v["ore"]]
    assert res["total_count"] == 11

  async def test_pages_every_sort_the_list_sends_under_every_filter_in_the_order_the_amounts_on_screen_give(
    self, session: AsyncSession, belopp: BeloppWorld
  ) -> None:
    s = belopp.s
    # What the list sends for a Belopp sort (missing_underlag_order) and the filters as list_missing_underlag_page passes
    # them: a needle is a pattern, and a voucher label also matches series + number.
    sorts: list[list[JournalListSortKey]] = [
      [BELOPP_DESC],
      [("total", True)],
      [BELOPP_DESC, ("description", True)],
      [("voucher", True), BELOPP_DESC],
      [("date", False), ("total", True)],
      [("description", True), BELOPP_DESC],
    ]
    filters: dict[str, dict[str, Any]] = {
      "every year": {},
      "one fiscal year": {"period_id": str(s.fiscal_period_id)},
      "a series": {"series": "B"},
      "a date range": {"date_from": "2026-03-01", "date_to": "2026-04-30"},
      "a text": {"search_pattern": "%programvara%"},
      "a voucher label": {"search_pattern": "%A1%", "search_voucher_series": "A", "search_voucher_number": 1},
    }
    amounts = await shown_amounts(session, s.user_id, s.company_id)
    own = {str(i) for i in belopp.v.values()}

    pages = 0
    for filter_name, narrowed in filters.items():
      whole = await missing_as(session, s.user_id, s.company_id, order=["id.asc"], **narrowed)
      ids = whole["ids"]
      assert ids, filter_name
      assert set(ids) <= own, filter_name
      if filter_name == "every year":
        assert set(ids) == own

      for sort in sorts:
        order = sort_tokens(*sort)
        paged: list[str] = []
        for offset in range(0, len(ids) + 2, 2):
          page = await missing_as(session, s.user_id, s.company_id, order=order, limit=2, offset=offset, **narrowed)
          assert (page["ok"], page["total_count"]) == (True, len(ids))
          paged += page["ids"]
          pages += 1
        assert paged == await order_by_shown_amount(session, ids, amounts, order), (filter_name, order)
    assert pages > 100

  async def test_never_returns_another_company_s_verifikat_or_reads_its_cash_accounts_and_refuses_its_company(
    self, session: AsyncSession, belopp: BeloppWorld
  ) -> None:
    v, foreign, order = belopp.v, belopp.foreign, sort_tokens(BELOPP_DESC)
    mine = ids_of(await missing_as(session, belopp.s.user_id, belopp.s.company_id, order=order, search_pattern="%programvara%"))
    assert not set(mine) & {*foreign.values(), *belopp.excluded}
    # 1687 is the other company's money account, not this one's: the verifikat shows its omslutning, 250, above its
    # three 200s.
    assert mine[0] == v["from1687"]
    assert set(mine) == {v["from1687"], v["rc2026B1"], v["rc2026A1"], v["rc2025A1"]}

    # The other company's member sees its own, its 1687 line as money.
    theirs = await missing_as(session, belopp.other.user_id, belopp.other.company_id, order=order, search_pattern="%programvara%")
    assert theirs == {"ok": True, "total_count": 3, "ids": [str(foreign["big"]), str(foreign["mid"]), str(foreign["from1687"])]}

    assert await missing_as(session, belopp.s.user_id, belopp.other.company_id, order=order) == FORBIDDEN

  async def test_reads_the_amounts_through_the_one_shared_rule_and_display_amount_the_per_row_column_is_gone(self, session: AsyncSession) -> None:
    """The set function moved into Python with its two callers (_DISPLAY_AMOUNT, joined by _page): neither SQL function
    exists, and the list has no body of the rule of its own."""
    for signature in ("public.display_amount(public.journal_entries)", "public.verifikat_display_amounts(uuid, uuid[])"):
      assert await scalar(session, "SELECT to_regprocedure(:s) IS NULL", s=signature) is True
    source = inspect.getsource(list_verifikat_missing_underlag)
    assert "_page(" in source
    assert not any(own in source for own in ("money_net", "debit_total", "cash_accounts"))
    assert "_DISPLAY_AMOUNT" in inspect.getsource(verifikat_list_rpc._page)
