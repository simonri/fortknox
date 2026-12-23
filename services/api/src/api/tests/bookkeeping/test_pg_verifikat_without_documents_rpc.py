"""Port of tests/pg/verifikat-without-documents-rpc.pg.test.ts (15 cases): the verifikat_without_documents RPC,
ported early by bookkeeping.tests.03 as
api.bookkeeping.verifikat_without_documents.verifikat_without_documents.

The predecessor applied min_amount in memory after the DB page: total_count ignored the filter and consecutive pages
overlapped. These cases pin the SQL-side behavior: filter-respecting total, disjoint and complete pages, since and until
filters, doc/draft exclusion, tenant guard. Accounted's "authenticated caller" is a signed-in caller (`as_user`) here; its
superuser pool is the user-less server path.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.verifikat_without_documents import VerifikatWithoutDocumentsResult, verifikat_without_documents
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(slots=True)
class World:
  s: Seeded
  # voucher_number -> journal entry id; amounts are voucher_number * 100 so min_amount splits the set
  seeded: dict[int, UUID]


async def call(
  session: AsyncSession,
  company_id: UUID | None,
  *,
  since: date | None = None,
  min_amount: int = 0,
  limit: int = 20,
  offset: int = 0,
  until: date | None = None,
) -> VerifikatWithoutDocumentsResult:
  return await verifikat_without_documents(session, company_id, since, min_amount, limit, offset, until)


async def attach_document(session: AsyncSession, s: Seeded, journal_entry_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO public.document_attachments
        (id, user_id, company_id, journal_entry_id, file_name, mime_type,
         file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:id, :u, :c, :je, 'underlag.pdf', 'application/pdf', 1024, :path, :sha, 'file_upload')
    """),
    {
      "id": uuid4(),
      "u": s.user_id,
      "c": s.company_id,
      "je": journal_entry_id,
      "path": f"documents/{s.company_id}/underlag.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
    },
  )


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  s = await seed_company(session)
  seeded: dict[int, UUID] = {}
  # 6 posted entries without documents: amounts 100..600, dates ascending
  for i in range(1, 7):
    seeded[i] = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=i,
      entry_date=date(2026, 6, i),
      description=f"no-doc {i}",
      lines=[Line("1930", debit_amount=i * 100), Line("3001", credit_amount=i * 100)],
    )

  # Posted entry WITH a document: must never appear
  with_doc = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=7,
    entry_date=date(2026, 6, 7),
    description="has doc",
    lines=[Line("1930", debit_amount=700), Line("3001", credit_amount=700)],
  )
  await attach_document(session, s, with_doc)

  # Draft entry: must never appear
  draft = await insert_draft_journal_entry(session, s, voucher_number=8, entry_date=date(2026, 6, 8), description="draft")
  await insert_balanced_lines(session, draft, 800)
  return World(s, seeded)


async def test_lists_posted_no_doc_entries_only_newest_first_with_gross_amounts(session: AsyncSession, world: World) -> None:
  res = await call(session, world.s.company_id)
  assert res["ok"] is True
  assert res["total_count"] == 6
  rows = res.get("verifikat", [])
  assert [r["voucher_number"] for r in rows] == [6, 5, 4, 3, 2, 1]
  assert rows[0]["gross_amount"] == Decimal(600)


async def test_total_count_respects_min_amount(session: AsyncSession, world: World) -> None:
  res = await call(session, world.s.company_id, min_amount=350)
  assert res["ok"] is True
  # amounts 400, 500, 600 pass the filter
  assert res["total_count"] == 3
  assert [r["voucher_number"] for r in res.get("verifikat", [])] == [6, 5, 4]


async def test_paginates_a_filtered_set_with_disjoint_complete_pages(session: AsyncSession, world: World) -> None:
  collected: list[str] = []
  offset = 0
  while True:
    res = await call(session, world.s.company_id, min_amount=250, limit=2, offset=offset)
    assert res["ok"] is True
    assert res["total_count"] == 4  # amounts 300..600
    rows = res.get("verifikat", [])
    if not rows:
      break
    collected.extend(r["journal_entry_id"] for r in rows)
    offset += len(rows)
    if offset >= res.get("total_count", 0):
      break
  # No duplicates (the old in-memory filter overlapped pages) ...
  assert len(set(collected)) == len(collected)
  # ... and no gaps: exactly the 4 entries >= 250.
  assert sorted(collected) == sorted(str(world.seeded[n]) for n in (3, 4, 5, 6))


async def test_respects_the_since_filter(session: AsyncSession, world: World) -> None:
  res = await call(session, world.s.company_id, since=date(2026, 6, 4))
  assert res["ok"] is True
  assert res["total_count"] == 3
  assert [r["voucher_number"] for r in res.get("verifikat", [])] == [6, 5, 4]


async def test_respects_the_until_filter_inclusive(session: AsyncSession, world: World) -> None:
  res = await call(session, world.s.company_id, until=date(2026, 6, 3))
  assert res["ok"] is True
  assert res["total_count"] == 3
  assert [r["voucher_number"] for r in res.get("verifikat", [])] == [3, 2, 1]


async def test_bounds_a_since_until_window_on_both_ends(session: AsyncSession, world: World) -> None:
  res = await call(session, world.s.company_id, since=date(2026, 6, 2), until=date(2026, 6, 4))
  assert res["ok"] is True
  assert res["total_count"] == 3
  assert [r["voucher_number"] for r in res.get("verifikat", [])] == [4, 3, 2]


async def test_pages_an_until_bounded_min_amount_filtered_set_with_a_truthful_total(session: AsyncSession, world: World) -> None:
  # amounts 300, 400 and 500 are dated on or before 2026-06-05 and reach 250
  first = await call(session, world.s.company_id, until=date(2026, 6, 5), min_amount=250, limit=2)
  second = await call(session, world.s.company_id, until=date(2026, 6, 5), min_amount=250, limit=2, offset=2)
  assert first["total_count"] == 3
  assert second["total_count"] == 3
  assert [r["voucher_number"] for r in [*first.get("verifikat", []), *second.get("verifikat", [])]] == [5, 4, 3]


async def test_answers_the_five_argument_call_as_before(session: AsyncSession, world: World) -> None:
  """until defaults to none."""
  res = await verifikat_without_documents(session, world.s.company_id, None, 0, 20, 0)
  assert res["total_count"] == 6


async def test_offset_past_the_end_returns_an_empty_page_with_a_truthful_total(session: AsyncSession, world: World) -> None:
  res = await call(session, world.s.company_id, min_amount=250, limit=2, offset=10)
  assert res["ok"] is True
  assert res["total_count"] == 4
  assert res.get("verifikat") == []


async def test_blocks_an_authenticated_caller_from_another_tenant(session: AsyncSession, world: World) -> None:
  stranger = await insert_user(session)
  async with as_user(session, stranger):
    res = await call(session, world.s.company_id)
  assert res["ok"] is False
  assert res.get("code") == "VERIFIKAT_WITHOUT_DOCUMENTS_FORBIDDEN"


async def test_rejects_a_null_company_id_for_authenticated_callers(session: AsyncSession, world: World) -> None:
  """NOT IN -> UNKNOWN bypass."""
  async with as_user(session, world.s.user_id):
    res = await call(session, None)
  assert res["ok"] is False
  assert res.get("code") == "VERIFIKAT_WITHOUT_DOCUMENTS_FORBIDDEN"


async def test_allows_an_authenticated_member_of_the_company(session: AsyncSession, world: World) -> None:
  async with as_user(session, world.s.user_id, world.s.company_id):
    res = await call(session, world.s.company_id)
  assert res["ok"] is True
  assert res["total_count"] == 6


@dataclass(slots=True)
class ReverseChargeWorld:
  company_id: UUID
  ids: dict[str, UUID]


@pytest_asyncio.fixture
async def reverse_charge(session: AsyncSession) -> ReverseChargeWorld:
  s = await seed_company(session)
  vouchers: dict[str, list[Line]] = {
    # EU service under omvänd betalningsskyldighet, paid from the bank.
    "rc_purchase": [Line("4535", debit_amount=1000), Line("2645", debit_amount=250), Line("2614", credit_amount=250), Line("1930", credit_amount=1000)],
    # No deduction right: the self-assessed moms lands on the cost account.
    "rc_not_deductible": [Line("6540", debit_amount=1250), Line("2614", credit_amount=250), Line("1930", credit_amount=1000)],
    # Credit note on a reverse-charge purchase: the legs flip sides.
    "rc_credit_note": [Line("1930", debit_amount=400), Line("2614", debit_amount=100), Line("4535", credit_amount=400), Line("2645", credit_amount=100)],
    # Import of goods at 12 %, self-assessed import moms.
    "import_goods": [Line("4000", debit_amount=2000), Line("2645", debit_amount=240), Line("2625", credit_amount=240), Line("2440", credit_amount=2000)],
    # Only the self-assessment pair: no money changed hands.
    "rc_pair_only": [Line("2645", debit_amount=250), Line("2614", credit_amount=250)],
    # Domestic purchase: debited moms is on the invoice and the bank row.
    "domestic": [Line("6110", debit_amount=800), Line("2641", debit_amount=200), Line("1930", credit_amount=1000)],
    # Reverse charge below 4 000 kr whose debit total reaches it.
    "rc_below_floor": [Line("4535", debit_amount=3500), Line("2645", debit_amount=875), Line("2614", credit_amount=875), Line("1930", credit_amount=3500)],
  }
  ids = {
    key: await insert_posted_journal_entry(session, s, voucher_number=n, entry_date=date(2026, 6, n), description=key, lines=lines)
    for n, (key, lines) in enumerate(vouchers.items(), start=1)
  }
  return ReverseChargeWorld(s.company_id, ids)


class TestGrossAmountUnderReverseChargeAndImport:
  """gross_amount is the amount of the affärshändelse as its underlag and bank row show it (crm#1062). Self-assessed
  reverse-charge and import moms (2614/2624/2634, 2615/2625/2635) is owed by the buyer to Skatteverket and is on
  neither, so it must not inflate the figure an agent matches against the bank or min_amount filters on."""

  @staticmethod
  async def amounts(session: AsyncSession, w: ReverseChargeWorld, min_amount: int = 0) -> tuple[VerifikatWithoutDocumentsResult, dict[str, Decimal]]:
    res = await call(session, w.company_id, min_amount=min_amount, limit=100)
    assert res["ok"] is True
    return res, {r["journal_entry_id"]: r["gross_amount"] for r in res.get("verifikat", [])}

  async def test_reports_the_amount_that_left_the_bank_for_a_reverse_charge_purchase(self, session: AsyncSession, reverse_charge: ReverseChargeWorld) -> None:
    _, by_id = await self.amounts(session, reverse_charge)
    assert by_id[str(reverse_charge.ids["rc_purchase"])] == 1000

  async def test_leaves_out_the_self_assessed_moms_whichever_side_and_account_it_is_on(self, session: AsyncSession, reverse_charge: ReverseChargeWorld) -> None:
    _, by_id = await self.amounts(session, reverse_charge)
    expected = {"rc_not_deductible": 1000, "rc_credit_note": 400, "import_goods": 2000, "rc_pair_only": 0, "domestic": 1000}
    assert {key: by_id[str(reverse_charge.ids[key])] for key in expected} == expected

  async def test_min_amount_and_total_count_use_the_same_amount(self, session: AsyncSession, reverse_charge: ReverseChargeWorld) -> None:
    res, by_id = await self.amounts(session, reverse_charge, 1000)
    # 1000, 1000, 1000, 2000 and 3500 pass; the credit note (400) and the pair (0) do not.
    assert res["total_count"] == 5
    assert str(reverse_charge.ids["rc_credit_note"]) not in by_id
    assert str(reverse_charge.ids["rc_pair_only"]) not in by_id

    floor = await call(session, reverse_charge.company_id, min_amount=4000)
    assert floor["total_count"] == 0
    assert floor.get("verifikat") == []
