"""import_sie_journal_entries (db_objects bookkeeping python_service; migration 20260910135510), ported into
api.bookkeeping.journal_rpc by the bookkeeping gate. Accounted had no test of its own beyond the viewer refusal
(tests/pg/security-role-gates-and-posting-integrity.pg.test.ts, ported in tests/integrity); its callers' tests mock
the RPC (src/lib/import/__tests__/sie-import.test.ts, import_export). These Fortknox cases pin the SQL's behaviour
against the real database: contiguous numbering per series, posted headers with their lines, the balance and
shape refusals that name the source voucher, the tenant and fiscal-period guards, and the #BTRANS/#RTRANS history.

The entries use sourceType 'opening_balance': an 'import' header needs an import batch (guard_sie_entry_provenance),
which only import_export's chunked SIE engine writes.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import RpcError, import_sie_journal_entries
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, scalar, seed_company, set_active_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def _entry(source_id: str, series: str = "A", amount: Any = 100, **extra: Any) -> dict[str, Any]:
  return {
    "sourceId": source_id,
    "series": series,
    "date": "2026-01-01",
    "description": f"Verifikat {source_id}",
    "sourceType": "opening_balance",
    "sourceSeries": series,
    "sourceNumber": 7,
    "lines": [
      {"account_number": "1930", "debit_amount": amount, "credit_amount": 0, "sort_order": 0, "dimensions": {"6": "P1"}},
      {"account_number": "2081", "debit_amount": 0, "credit_amount": amount, "sort_order": 1},
    ],
    **extra,
  }


async def _seed(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await set_active_company(session, s.user_id, s.company_id)
  return s


class TestImportSieJournalEntries:
  async def test_posts_each_series_with_a_contiguous_block_of_numbers_in_payload_order(self, session: AsyncSession) -> None:
    s = await _seed(session)
    await session.execute(
      text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :fp, 'A', 4)"),
      {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id},
    )
    entries = [_entry("A1"), _entry("B1", series="B"), _entry("A2"), _entry("X", series="")]
    result = await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, entries)
    inserted = result["inserted_entries"]
    assert [(e["sourceId"], e["series"], e["voucherNumber"], e["sourceType"]) for e in inserted] == [
      ("A1", "A", 5, "opening_balance"),
      ("B1", "B", 1, "opening_balance"),
      ("A2", "A", 6, "opening_balance"),
      ("X", "A", 7, "opening_balance"),
    ]
    assert (result["skipped_duplicates"], result["validation_errors"]) == ([], [])
    header = (
      (
        await session.execute(
          text(
            "SELECT status, source_voucher_series, source_voucher_number, entry_date::text AS d, committed_at IS NOT NULL AS c"
            + " FROM journal_entries WHERE id = :id"
          ),
          {"id": inserted[0]["id"]},
        )
      )
      .mappings()
      .one()
    )
    assert dict(header) == {"status": "posted", "source_voucher_series": "A", "source_voucher_number": 7, "d": "2026-01-01", "c": True}
    lines = (
      await session.execute(
        text(
          "SELECT account_number, debit_amount, credit_amount, currency, dimensions FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"
        ),
        {"id": inserted[0]["id"]},
      )
    ).all()
    assert [(r[0], int(r[1]), int(r[2]), r[3], r[4]) for r in lines] == [("1930", 100, 0, "SEK", {"6": "P1"}), ("2081", 0, 100, "SEK", {})]
    last = await scalar(session, "SELECT last_number FROM voucher_sequences WHERE company_id = :c AND voucher_series = 'A'", c=s.company_id)
    assert last == 7

  async def test_returns_the_empty_result_for_an_empty_batch(self, session: AsyncSession) -> None:
    s = await _seed(session)
    result = await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [])
    assert result == {"inserted_entries": [], "skipped_duplicates": [], "validation_errors": []}

  async def test_refuses_a_payload_that_is_not_an_array(self, session: AsyncSession) -> None:
    s = await _seed(session)
    with pytest.raises(RpcError, match="p_entries must be a JSON array"):
      await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, {"sourceId": "A1"})

  async def test_refuses_an_entry_without_lines_before_any_write_naming_its_source_voucher(self, session: AsyncSession) -> None:
    s = await _seed(session)
    entries = [_entry("A1"), {**_entry("A2"), "lines": []}]
    with pytest.raises(RpcError, match="SIE journal entry A2 has no lines"):
      await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, entries)
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0

  async def test_rolls_the_whole_batch_back_on_an_unbalanced_voucher_naming_it(self, session: AsyncSession) -> None:
    s = await _seed(session)
    bad = _entry("A2")
    bad["lines"][1]["credit_amount"] = 90
    with pytest.raises(RpcError, match=r"SIE journal entry A2 is unbalanced \(debit 100(\.00)?, credit 90(\.00)?\)"):
      await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [_entry("A1"), bad])
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0
    assert await scalar(session, "SELECT count(*) FROM voucher_sequences WHERE company_id = :c", c=s.company_id) == 0

  async def test_refuses_a_zero_voucher(self, session: AsyncSession) -> None:
    s = await _seed(session)
    with pytest.raises(RpcError, match="SIE journal entry Z is unbalanced"):
      await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [_entry("Z", amount=0)])

  async def test_refuses_another_companys_fiscal_period(self, session: AsyncSession) -> None:
    s = await _seed(session)
    other = await seed_company(session)
    with pytest.raises(RpcError, match="does not belong to company") as raised:
      await import_sie_journal_entries(session, s.company_id, s.user_id, other.fiscal_period_id, [_entry("A1")])
    assert raised.value.sqlstate == "42501"

  async def test_refuses_a_signed_in_caller_who_is_not_a_member_or_names_another_user(self, session: AsyncSession) -> None:
    s = await _seed(session)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      with pytest.raises(RpcError, match="caller is not a member") as raised:
        await import_sie_journal_entries(session, s.company_id, stranger, s.fiscal_period_id, [_entry("A1")])
    assert raised.value.sqlstate == "42501"
    colleague = await insert_user(session)
    await insert_company_member(session, s.company_id, colleague, "member")
    async with as_user(session, colleague, s.company_id):
      with pytest.raises(RpcError, match="p_user_id must match") as raised:
        await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [_entry("A1")])
    assert raised.value.sqlstate == "42501"

  async def test_a_signed_in_writer_imports_as_themselves(self, session: AsyncSession) -> None:
    s = await _seed(session)
    async with as_user(session, s.user_id, s.company_id):
      result = await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [_entry("A1")])
    assert [e["voucherNumber"] for e in result["inserted_entries"]] == [1]

  async def test_an_import_header_needs_the_sie_engines_batch(self, session: AsyncSession) -> None:
    s = await _seed(session)
    with pytest.raises(RpcError, match="SIE imports require a durable batch identity"):
      await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [{**_entry("A1"), "sourceType": ""}])


async def _sie_import(session: AsyncSession, s: Seeded) -> UUID:
  import_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO sie_imports (id, company_id, user_id, filename, file_hash, sie_type, status)
      VALUES (:id, :c, :u, 'bokio.se', :h, 4, 'completed')
    """),
    {"id": import_id, "c": s.company_id, "u": s.user_id, "h": uuid4().hex},
  )
  return import_id


class TestSieCorrectionHistory:
  async def test_writes_one_sie_import_rattelse_row_with_the_struck_and_added_snapshots(self, session: AsyncSession) -> None:
    s = await _seed(session)
    import_id = await _sie_import(session, s)
    corrections = {
      "struck": [{"account_number": " 1930 ", "debit_amount": "100.005", "credit_amount": None, "line_description": "  ", "signature": "AB"}],
      "added": [{"account_number": "1931", "debit_amount": 100, "sort_order": 4}, "not-an-object"],
      "signature": " RS ",
    }
    result = await import_sie_journal_entries(
      session, s.company_id, s.user_id, s.fiscal_period_id, [_entry("A1", corrections=corrections, sieImportId=str(import_id)), _entry("A2")]
    )
    entry_id = result["inserted_entries"][0]["id"]
    rows = (
      (
        await session.execute(
          text("""
            SELECT journal_entry_id::text AS e, rattelse_type, struck_lines, added_lines, actor, source, sie_import_id, external_signature
            FROM journal_entry_rattelse_log WHERE company_id = :c
          """),
          {"c": s.company_id},
        )
      )
      .mappings()
      .all()
    )
    assert len(rows) == 1
    row = rows[0]
    assert (row["e"], row["rattelse_type"], row["actor"], row["source"], row["sie_import_id"], row["external_signature"]) == (
      entry_id,
      "lines",
      None,
      "sie_import",
      import_id,
      "RS",
    )
    struck = [{k: v for k, v in line.items() if k != "id"} for line in row["struck_lines"]]
    assert struck == [
      {
        "journal_entry_id": entry_id,
        "account_number": "1930",
        "debit_amount": 100.01,
        "credit_amount": 0,
        "currency": "SEK",
        "line_description": None,
        "sort_order": 0,
        "signature": "AB",
      }
    ]
    added = [{k: v for k, v in line.items() if k != "id"} for line in row["added_lines"]]
    assert added == [
      {
        "journal_entry_id": entry_id,
        "account_number": "1931",
        "debit_amount": 100,
        "credit_amount": 0,
        "currency": "SEK",
        "line_description": None,
        "sort_order": 4,
        "signature": None,
      }
    ]

  async def test_refuses_correction_history_naming_another_companys_sie_import(self, session: AsyncSession) -> None:
    s = await _seed(session)
    other = await seed_company(session)
    foreign = await _sie_import(session, other)
    entry = _entry("A1", corrections={"struck": [{"account_number": "1930", "debit_amount": 1}]}, sieImportId=str(foreign))
    with pytest.raises(RpcError, match=f"sie import {foreign} does not belong to company") as raised:
      await import_sie_journal_entries(session, s.company_id, s.user_id, s.fiscal_period_id, [entry])
    assert raised.value.sqlstate == "42501"
    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=s.company_id) == 0
