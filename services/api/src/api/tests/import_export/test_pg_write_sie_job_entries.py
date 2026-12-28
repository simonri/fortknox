"""write_sie_job_entries on real Postgres (port of src/lib/import/__tests__/sie-import-atomic.pg.test.ts): a chunk of an
import posts whole or not at all, numbered per series in payload order, with the source system's corrections in the
rättelselogg."""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.sie import service
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, seed_company
from api.tests.fixtures.sie_writer import sie_writer_entries
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def line(account: str | None, debit: float = 0, credit: float = 0, order: int = 0, **values: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "currency": "SEK", "sort_order": order, **values}


def lines(amount: float) -> list[dict[str, Any]]:
  return [line("5010", amount), line("1930", credit=amount, order=1)]


def entry(source_id: str, day: str, description: str, rows: list[dict[str, Any]], **values: Any) -> dict[str, Any]:
  return {"sourceId": source_id, "series": source_id[0], "date": day, "description": description, "sourceType": "import", "lines": rows, **values}


async def write(session: AsyncSession, s: Seeded, *entries: dict[str, Any], period: UUID | None = None) -> list[dict[str, Any]]:
  batch = await sie_writer_entries(session, s.company_id, s.user_id, list(entries))
  return (await service.write_sie_job_entries(session, s.company_id, s.user_id, period or s.fiscal_period_id, batch))["inserted_entries"]


async def refused(session: AsyncSession, s: Seeded, match: str, *entries: dict[str, Any], period: UUID | None = None) -> None:
  """The call raises and leaves neither a verifikat, a number nor a log row."""
  with pytest.raises(Exception, match=match):
    async with session.begin_nested():
      await write(session, s, *entries, period=period)
  for table in ("journal_entries", "voucher_sequences", "journal_entry_rattelse_log"):
    assert await rows(session, f"SELECT id FROM {table} WHERE company_id = :c", c=s.company_id) == [], table


async def rows(session: AsyncSession, statement: str, **params: Any) -> list[tuple[Any, ...]]:
  return [tuple(row) for row in await session.execute(text(statement), params)]


async def insert_sie_import(session: AsyncSession, s: Seeded) -> UUID:
  statement = (
    "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status) VALUES (:c, :u, 'fixture.se', :h, 4, 'completed') RETURNING id"
  )
  return (await session.execute(text(statement), {"c": s.company_id, "u": s.user_id, "h": uuid4().hex})).scalar_one()


class TestWriter:
  async def test_a_refused_line_takes_the_header_and_the_number_with_it(self, session: AsyncSession) -> None:
    bad = [line("1930", 100, line_description="Bank"), line(None, credit=100, order=1, line_description="Invalid line")]
    await refused(session, await seed_company(session), "account_number", entry("A1", "2026-01-15", "Bad imported voucher", bad))

  async def test_carries_the_dimensions_to_the_generated_mirrors(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # SIE object codes: 1 = kostnadsställe, 6 = projekt.
    tagged = [line("5010", 100, dimensions={"1": "CC-10", "6": "PROJ-X"}), line("1930", credit=100, order=1)]
    assert len(await write(session, s, entry("A1", "2026-02-01", "Dimensioned import", tagged, sourceSeries="A", sourceNumber=1))) == 1
    assert await rows(session, "SELECT status FROM journal_entries WHERE company_id = :c", c=s.company_id) == [("posted",)]
    found = await rows(
      session,
      "SELECT l.dimensions, l.cost_center, l.project FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id "
      + "WHERE je.company_id = :c AND l.account_number = '5010'",
      c=s.company_id,
    )
    assert found == [({"1": "CC-10", "6": "PROJ-X"}, "CC-10", "PROJ-X")]

  async def test_rejects_an_unbalanced_verifikat(self, session: AsyncSession) -> None:
    unbalanced = entry("A1", "2026-02-01", "Unbalanced import", [line("5010", 100), line("1930", credit=90, order=1)])
    await refused(session, await seed_company(session), "(?i)unbalanced", unbalanced)

  async def test_rejects_another_companys_period(self, session: AsyncSession) -> None:
    a, b = await seed_company(session), await seed_company(session)
    foreign = entry("A1", "2026-02-01", "Foreign fiscal period", lines(100))
    await refused(session, a, "(?i)does not belong to company", foreign, period=b.fiscal_period_id)

  async def test_writes_the_source_systems_corrections_to_the_log_and_not_the_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    sie_import = await insert_sie_import(session, s)
    history = {
      "struck": [line("5010", 1200, line_description="Lokalhyra", signature="EL")],
      "added": [line("6540", 1200, line_description="IT", signature="AB")],
      "signature": "EL",
    }
    booked = [line("6540", 1200, line_description="IT"), line("1930", credit=1200, order=1, line_description="Bank")]
    corrected = entry("A7", "2026-03-01", "Corrected in source", booked, sourceSeries="A", sourceNumber=7, sieImportId=str(sie_import), corrections=history)
    plain = entry("A8", "2026-03-02", "Plain voucher", lines(100), sourceSeries="A", sourceNumber=8)
    inserted = await write(session, s, corrected, plain)
    assert [row["sourceId"] for row in inserted] == ["A7", "A8"]
    corrected_id = UUID(str(inserted[0]["id"]))
    accounts = await rows(session, "SELECT account_number FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order", e=corrected_id)
    assert accounts == [("6540",), ("1930",)]

    ((*head, struck, added),) = await rows(
      session,
      "SELECT journal_entry_id, rattelse_type, source, sie_import_id, external_signature, actor, struck_lines, added_lines "
      + "FROM journal_entry_rattelse_log WHERE company_id = :c",
      c=s.company_id,
    )
    assert head == [corrected_id, "lines", "sie_import", sie_import, "EL", None]
    # The shape correct_entry_lines_inline stores, so the verifikat page shows both alike.
    (snapshot,) = struck
    assert isinstance(snapshot["id"], str)
    assert snapshot.items() >= {**history["struck"][0], "journal_entry_id": str(corrected_id)}.items()
    assert added[0].items() >= {"account_number": "6540", "debit_amount": 1200, "signature": "AB"}.items()
    with pytest.raises(Exception, match="oföränderlig"):
      await session.execute(text("DELETE FROM journal_entry_rattelse_log WHERE company_id = :c"), {"c": s.company_id})

  async def test_rejects_corrections_of_another_companys_import(self, session: AsyncSession) -> None:
    s, other = await seed_company(session), await seed_company(session)
    foreign = await insert_sie_import(session, other)
    history = {"struck": [line("5010", 100, line_description=None)], "added": [], "signature": None}
    corrected = entry("A1", "2026-03-01", "Foreign provenance", lines(100), sieImportId=str(foreign), corrections=history)
    await refused(session, s, "does not belong to company", corrected)

  async def test_numbers_each_series_in_payload_order(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    given = [("B1", 1, 10), ("C1", 1, 20), ("B2", 2, 30), ("B3", 3, 40), ("C2", 2, 50)]
    inserted = await write(session, s, *(entry(ref, f"2026-02-0{day}", ref.lower(), lines(amount)) for ref, day, amount in given))
    assert [(row["sourceId"], row["series"], row["voucherNumber"]) for row in inserted] == [
      ("B1", "B", 1),
      ("C1", "C", 1),
      ("B2", "B", 2),
      ("B3", "B", 3),
      ("C2", "C", 2),
    ]
    assert {row["sourceType"] for row in inserted} == {"import"}
    booked = await rows(
      session,
      "SELECT je.voucher_series, je.voucher_number, je.description, sum(l.debit_amount), je.status, je.committed_at IS NOT NULL FROM journal_entries je "
      + "JOIN journal_entry_lines l ON l.journal_entry_id = je.id WHERE je.company_id = :c GROUP BY je.id ORDER BY 1, 2",
      c=s.company_id,
    )
    expected = [("B", 1, "b1", 10), ("B", 2, "b2", 30), ("B", 3, "b3", 40), ("C", 1, "c1", 20), ("C", 2, "c2", 50)]
    assert booked == [(*row, "posted", True) for row in expected]
    sequences = "SELECT voucher_series, last_number FROM voucher_sequences WHERE company_id = :c ORDER BY 1"
    assert await rows(session, sequences, c=s.company_id) == [("B", 3), ("C", 2)]

  async def test_shares_the_series_with_the_engine(self, session: AsyncSession) -> None:
    s = await seed_company(session)

    async def commit() -> int:
      draft = await insert_draft_journal_entry(session, s, entry_date=date(2026, 6, 1))
      await insert_balanced_lines(session, draft)
      return (await commit_journal_entry(session, s.company_id, draft))["voucher_number"]

    assert await commit() == 1
    inserted = await write(session, s, entry("A1", "2026-02-01", "imp1", lines(10)), entry("A2", "2026-02-02", "imp2", lines(20)))
    assert [row["voucherNumber"] for row in inserted] == [2, 3]
    assert await commit() == 4
    posted = "SELECT voucher_number FROM journal_entries WHERE company_id = :c AND status = 'posted' ORDER BY 1"
    assert await rows(session, posted, c=s.company_id) == [(1,), (2,), (3,), (4,)]

  async def test_keeps_the_oresutjamning_line(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    rounded = [line("5010", 100), line("1930", credit=99.63, order=1), line("3740", credit=0.37, order=2, line_description="Öresutjämning")]
    (inserted,) = await write(session, s, entry("A1", "2026-02-01", "Rounded in source", rounded))
    booked = await rows(
      session,
      "SELECT account_number, debit_amount::float8, credit_amount::float8, line_description, sort_order FROM journal_entry_lines "
      + "WHERE journal_entry_id = :e ORDER BY sort_order",
      e=UUID(str(inserted["id"])),
    )
    assert booked == [("5010", 100, 0, None, 0), ("1930", 0, 99.63, None, 1), ("3740", 0, 0.37, "Öresutjämning", 2)]

  async def test_names_the_verifikat_that_has_no_lines(self, session: AsyncSession) -> None:
    given = (entry("A1", "2026-02-01", "ok", lines(10)), entry("A2", "2026-02-02", "empty", []))
    await refused(session, await seed_company(session), "SIE journal entry A2 has no lines", *given)

  async def test_refuses_a_closed_period(self, session: AsyncSession) -> None:
    s = await seed_company(session, is_closed=True)
    await refused(session, s, "(?i)locked/closed fiscal period", entry("A1", "2026-02-01", "Into closed period", lines(10)))


async def test_an_imported_history_row_claims_no_actor(session: AsyncSession) -> None:
  s = await seed_company(session)
  with pytest.raises(Exception, match="journal_entry_rattelse_log_import_provenance_check"):
    await session.execute(
      text(
        "INSERT INTO journal_entry_rattelse_log (company_id, journal_entry_id, rattelse_type, struck_lines, added_lines, actor, source) "
        + "VALUES (:c, gen_random_uuid(), 'lines', '[]', '[]', gen_random_uuid(), 'sie_import')"
      ),
      {"c": s.company_id},
    )
