"""Port of src/app/api/bookkeeping/journal-entries/__tests__/list-filters.pg.test.ts.

The p_exclude_draft / p_collapse_corrections / p_series parameters of list_fiscal_period_entries_with_related
(migrations 20260621130500, 20260629160000, 20260927201017) and its same-date tiebreak (#972):

- exclude_draft keeps drafts off the committed list; an explicit status='draft' still returns them.
- collapse_corrections renders a correction group as one row, the live correction; a pure storno (no correction)
  stays visible with its original (#3149).
- series filters inside the query, so total_count is the filtered count and pagination holds (#798).

Migration 20261112100013 rewrote the function to count and sort the keys and read the full rows for the page only;
the last three cases pin what that rewrite must not change: the cross-year payments and their out_of_period mark,
the page cut with its total, and the row payload. Accounted also read the cross-year list as the signed-in member
under RLS; Fortknox has no RLS (tenancy is the app's), so that read is the company-scoped call itself.

The RPC is bookkeeping's python_service (ported by bookkeeping.api.02), so every case calls
api.bookkeeping.service.list_fiscal_period_entries_with_related. The headers are
inserted directly with their final status and balanced lines in the same transaction, as Accounted's helper did.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import list_fiscal_period_entries_with_related
from api.tests.fixtures.pg import Seeded, commit_checks, insert_fiscal_period, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert_entry(
  session: AsyncSession,
  seeded: Seeded,
  *,
  status: str,
  source_type: str,
  voucher_number: int,
  description: str,
  voucher_series: str = "A",
  entry_date: date = date(2026, 6, 1),
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  source_id: UUID | None = None,
  fiscal_period_id: UUID | None = None,
  with_lines: bool = False,
) -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type,
         status, reverses_id, correction_of_id, source_id)
      VALUES (:id, :u, :c, :fp, :n, :series, :d, :description, :source_type, :status, :reverses_id, :correction_of_id, :source_id)
    """),
    {
      "id": entry_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "fp": fiscal_period_id or seeded.fiscal_period_id,
      "n": voucher_number,
      "series": voucher_series,
      "d": entry_date,
      "description": description,
      "source_type": source_type,
      "status": status,
      "reverses_id": reverses_id,
      "correction_of_id": correction_of_id,
      "source_id": source_id,
    },
  )
  if with_lines:
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        VALUES (:je, '1930', 1000, 0), (:je, '3001', 0, 1000)
      """),
      {"je": entry_id},
    )
  await commit_checks(session)
  return entry_id


async def _list(
  session: AsyncSession,
  seeded: Seeded,
  *,
  status: str | None = None,
  exclude_draft: bool = False,
  collapse: Any = False,
  series: str | None = None,
  limit: int = 100,
  offset: int = 0,
  sort_date: Any = "desc",
  include_related: bool = True,
  period_id: UUID | None = None,
  date_from: str | None = None,
  date_to: str | None = None,
) -> list[tuple[dict[str, Any], int]]:
  return await list_fiscal_period_entries_with_related(
    session,
    seeded.company_id,
    period_id or seeded.fiscal_period_id,
    include_related=include_related,
    status=status,
    date_from=date_from,
    date_to=date_to,
    sort_date=sort_date,
    limit=limit,
    offset=offset,
    exclude_draft=exclude_draft,
    collapse_corrections=collapse,
    series=series,
  )


def _ids(rows: list[tuple[dict[str, Any], int]]) -> list[str]:
  return [entry["id"] for entry, _ in rows]


async def test_excludes_drafts_and_collapses_a_correction_group_to_the_live_correction(session: AsyncSession) -> None:
  s = await seed_company(session)
  posted = await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=10, with_lines=True, description="Plain posted")
  draft = await _insert_entry(session, s, status="draft", source_type="manual", voucher_number=0, description="Draft")
  # Correction group: the original is reversed, the storno reverses it, the correction replaces it.
  original = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=11, with_lines=True, description="Original")
  storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=12, reverses_id=original, with_lines=True, description="Storno"
  )
  correction = await _insert_entry(
    session, s, status="posted", source_type="correction", voucher_number=13, correction_of_id=original, with_lines=True, description="Correction"
  )

  # Default (no filters): every row shows.
  every = await _list(session, s)
  assert {str(i) for i in (posted, draft, original, storno, correction)} <= set(_ids(every))
  assert int(every[0][1]) == 5

  # Committed list: drafts, stornos and reversed-corrected originals hidden.
  filtered = await _list(session, s, exclude_draft=True, collapse=True)
  ids = _ids(filtered)
  assert {str(posted), str(correction)} <= set(ids)
  assert str(draft) not in ids
  assert str(storno) not in ids
  assert str(original) not in ids
  assert int(filtered[0][1]) == 2


async def test_keeps_a_pure_storno_visible_under_collapse_corrections(session: AsyncSession) -> None:
  s = await seed_company(session)
  # Two-row group: a duplicate reversed and never replaced. The storno is the only row carrying its voucher number.
  duplicate = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=43, with_lines=True, description="Duplicate")
  pure_storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=44, reverses_id=duplicate, with_lines=True, description="Storno of duplicate"
  )
  # Three-row group beside it: still folds to the live correction.
  original = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=45, with_lines=True, description="Original")
  storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=46, reverses_id=original, with_lines=True, description="Storno"
  )
  correction = await _insert_entry(
    session, s, status="posted", source_type="correction", voucher_number=47, correction_of_id=original, with_lines=True, description="Correction"
  )

  collapsed = await _list(session, s, collapse=True, sort_date="asc")
  ids = _ids(collapsed)
  assert ids == [str(duplicate), str(pure_storno), str(correction)]
  assert str(original) not in ids
  assert str(storno) not in ids
  # The series reads 43, 44, 47: no hole where the pure storno sits.
  assert [entry["voucher_number"] for entry, _ in collapsed] == [43, 44, 47]
  assert int(collapsed[0][1]) == 3


async def test_folds_a_corrected_group_for_a_null_collapse_flag_too_and_nothing_for_false(session: AsyncSession) -> None:
  # Migration 20261114132547 moved the collapse flag into a set the list anti-joins against
  # (`p_collapse_corrections IS NOT FALSE`). A NULL flag folded a corrected group before and must still do so.
  s = await seed_company(session)
  posted = await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=20, with_lines=True, description="Plain posted")
  original = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=21, with_lines=True, description="Original")
  storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=22, reverses_id=original, with_lines=True, description="Storno"
  )
  correction = await _insert_entry(
    session, s, status="posted", source_type="correction", voucher_number=23, correction_of_id=original, with_lines=True, description="Correction"
  )

  null_flag = await _list(session, s, exclude_draft=True, collapse=None, sort_date="asc")
  assert _ids(null_flag) == [str(posted), str(correction)]
  assert int(null_flag[0][1]) == 2

  not_collapsed = await _list(session, s, exclude_draft=True, collapse=False, sort_date="asc")
  assert _ids(not_collapsed) == [str(posted), str(original), str(storno), str(correction)]
  assert int(not_collapsed[0][1]) == 4


async def test_still_returns_drafts_when_status_draft_is_requested_explicitly(session: AsyncSession) -> None:
  s = await seed_company(session)
  await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=10, with_lines=True, description="Posted")
  draft = await _insert_entry(session, s, status="draft", source_type="manual", voucher_number=0, description="Draft")
  # exclude_draft must not cancel the explicit ask.
  assert _ids(await _list(session, s, status="draft", exclude_draft=True)) == [str(draft)]


async def test_filters_by_voucher_series_with_a_total_count_over_the_filtered_set(session: AsyncSession) -> None:
  s = await seed_company(session)
  for n in (1, 2):
    await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=n, voucher_series="A", with_lines=True, description=f"A{n}")
  for n in (1, 2, 3):
    await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=n, voucher_series="B", with_lines=True, description=f"B{n}")

  assert int((await _list(session, s))[0][1]) == 5

  series_b = await _list(session, s, series="B")
  assert len(series_b) == 3
  assert all(entry["voucher_series"] == "B" for entry, _ in series_b)
  assert int(series_b[0][1]) == 3

  # #798: a page smaller than the filtered set truncates, but total_count still reports the full filtered count.
  first_page = await _list(session, s, series="B", limit=2)
  assert len(first_page) == 2
  assert int(first_page[0][1]) == 3


async def test_tiebreaks_same_date_vouchers_in_the_date_sort_direction(session: AsyncSession) -> None:
  s = await seed_company(session)
  spec = [(4, "06-01"), (5, "06-07"), (6, "06-07"), (7, "06-07"), (8, "06-08"), (9, "06-09"), (10, "06-10"), (11, "06-10"), (12, "06-10"), (13, "06-11")]
  for n, day in spec:
    await _insert_entry(
      session, s, status="posted", source_type="manual", voucher_number=n, entry_date=date.fromisoformat(f"2026-{day}"), with_lines=True, description=f"A{n}"
    )

  desc = await _list(session, s, sort_date="desc")
  assert [entry["voucher_number"] for entry, _ in desc] == [13, 12, 11, 10, 9, 8, 7, 6, 5, 4]
  asc = await _list(session, s, sort_date="asc")
  assert [entry["voucher_number"] for entry, _ in asc] == [4, 5, 6, 7, 8, 9, 10, 11, 12, 13]


async def test_lists_a_payment_booked_in_another_year_under_the_year_of_its_invoice_marked_out_of_period_and_counted(session: AsyncSession) -> None:
  s = await seed_company(session)
  next_year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))

  customer_id, invoice_id, other_invoice_id = uuid4(), uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Test Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": s.user_id, "c": s.company_id},
  )
  # One invoice dated in 2026, one dated in 2027: only the first makes a 2027 payment a row of the 2026 list.
  for inv_id, invoice_date in ((invoice_id, date(2026, 12, 15)), (other_invoice_id, date(2027, 1, 5))):
    await session.execute(
      text("""
        INSERT INTO invoices
          (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, currency, subtotal, vat_amount, total,
           vat_treatment, vat_rate, status, paid_amount, remaining_amount)
        VALUES (:id, :u, :c, :customer, :number, :d, :d, 'SEK', 1000, 0, 1000, 'standard_25', 25, 'sent', 0, 1000)
      """),
      {"id": inv_id, "u": s.user_id, "c": s.company_id, "customer": customer_id, "number": f"F-{str(inv_id)[:8]}", "d": invoice_date},
    )

  # The supplier side of the same rule: a 2026 supplier invoice paid in 2027.
  supplier_id, supplier_invoice_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Test Leverantör AB')"),
    {"id": supplier_id, "u": s.user_id, "c": s.company_id},
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date)
      VALUES (:id, :u, :c, :supplier, 1, 'INV-1', '2026-12-20', '2027-01-19')
    """),
    {"id": supplier_invoice_id, "u": s.user_id, "c": s.company_id, "supplier": supplier_id},
  )

  def entry(**kwargs: Any) -> Any:
    return _insert_entry(session, s, status="posted", with_lines=True, **kwargs)

  own = await entry(source_type="manual", voucher_number=1, entry_date=date(2026, 12, 15), description="Own year")
  related = await entry(
    fiscal_period_id=next_year, source_type="invoice_paid", source_id=invoice_id, voucher_number=1, entry_date=date(2027, 1, 10), description="Paid next year"
  )
  unrelated = await entry(
    fiscal_period_id=next_year,
    source_type="invoice_paid",
    source_id=other_invoice_id,
    voucher_number=2,
    entry_date=date(2027, 1, 11),
    description="Next year invoice, next year payment",
  )
  other_kind = await entry(
    fiscal_period_id=next_year, source_type="manual", source_id=invoice_id, voucher_number=3, entry_date=date(2027, 1, 12), description="Not a payment kind"
  )
  related_supplier = await entry(
    fiscal_period_id=next_year,
    source_type="supplier_invoice_paid",
    source_id=supplier_invoice_id,
    voucher_number=4,
    entry_date=date(2027, 1, 13),
    description="Supplier invoice paid next year",
  )
  # A draft related payment stays off the committed list, like a draft of the year.
  draft_related = await _insert_entry(
    session,
    s,
    fiscal_period_id=next_year,
    status="draft",
    source_type="invoice_paid",
    source_id=invoice_id,
    voucher_number=0,
    entry_date=date(2027, 1, 14),
    description="Draft payment next year",
  )

  rows = await _list(session, s, exclude_draft=True, collapse=True)
  # Newest first: the 2027 payments sort above the 2026 row they belong with.
  assert _ids(rows) == [str(related_supplier), str(related), str(own)]
  assert [entry["out_of_period"] for entry, _ in rows] == [True, True, False]
  assert int(rows[0][1]) == 3
  for absent in (unrelated, other_kind, draft_related):
    assert str(absent) not in _ids(rows)

  # The date range applies to the related rows too.
  ranged = await _list(session, s, exclude_draft=True, collapse=True, date_from="2027-01-12", date_to="2027-12-31")
  assert _ids(ranged) == [str(related_supplier)]
  assert int(ranged[0][1]) == 1

  # The same payments are ordinary rows of their own year, counted once.
  next_year_rows = await _list(session, s, exclude_draft=True, collapse=True, period_id=next_year)
  assert _ids(next_year_rows) == [str(related_supplier), str(other_kind), str(unrelated), str(related)]
  assert all(entry["out_of_period"] is False for entry, _ in next_year_rows)
  assert int(next_year_rows[0][1]) == 4

  # Without the related arm the 2026 list is the year's own verifikat.
  own_only = await _list(session, s, include_related=False)
  assert _ids(own_only) == [str(own)]
  assert int(own_only[0][1]) == 1


async def test_cuts_the_page_out_of_the_sorted_set_and_reports_the_whole_set_on_every_page(session: AsyncSession) -> None:
  s = await seed_company(session)
  for n in (1, 2, 3, 4, 5):
    await _insert_entry(
      session, s, status="posted", source_type="manual", voucher_number=n, entry_date=date(2026, 6, n), with_lines=True, description=f"A{n}"
    )
  # A draft is outside the committed list and its total.
  await _insert_entry(session, s, status="draft", source_type="manual", voucher_number=0, description="Draft")

  page_two = await _list(session, s, exclude_draft=True, collapse=True, limit=2, offset=2)
  assert [entry["voucher_number"] for entry, _ in page_two] == [3, 2]
  assert [int(total) for _, total in page_two] == [5, 5]

  last_page = await _list(session, s, exclude_draft=True, collapse=True, limit=2, offset=4, sort_date="asc")
  assert [entry["voucher_number"] for entry, _ in last_page] == [5]
  assert int(last_page[0][1]) == 5

  # Past the end there is no row to carry a total: the caller reads zero rows.
  assert await _list(session, s, exclude_draft=True, collapse=True, limit=2, offset=10) == []


async def test_answers_the_whole_verifikat_for_each_row_of_the_page_its_columns_and_its_lines(session: AsyncSession) -> None:
  s = await seed_company(session)
  with_lines = await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=7, with_lines=True, description="With lines")

  [(row, _)] = await _list(session, s, exclude_draft=True, collapse=True)
  assert {k: row[k] for k in ("id", "voucher_series", "voucher_number", "description", "status", "out_of_period")} == {
    "id": str(with_lines),
    "voucher_series": "A",
    "voucher_number": 7,
    "description": "With lines",
    "status": "posted",
    "out_of_period": False,
  }
  assert row["company_id"] == str(s.company_id)
  assert row["fiscal_period_id"] == str(s.fiscal_period_id)
  assert "total" not in row
  # The helper's two lines share sort_order 0, so their order is not pinned here.
  lines = sorted((line["account_number"], float(line["debit_amount"]), float(line["credit_amount"])) for line in row["lines"])
  assert lines == [("1930", 1000, 0), ("3001", 0, 1000)]
