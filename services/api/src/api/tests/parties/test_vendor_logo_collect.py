"""Port of src/lib/vendor-logos/__tests__/collect.test.ts, against real rows in place of the chain-answering mock: the
daily collect reads a year of suppliers, inbox documents and bank rows across every company, keyset-paged, and a bank read
covers two weeks of rows, never the year. Paging that skips or repeats a row fails the counts."""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.common.dates import add_days_iso, today_iso_stockholm
from api.models.user import User
from api.parties.vendor_logos.collect import (
  COLLECT_BANK_WINDOW_DAYS,
  COLLECT_PAGE,
  COLLECT_WINDOW_DAYS,
  bank_windows,
  collect_candidate_domains,
  read_after_id,
  static_domains,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 11, 22, 3, 20, tzinfo=UTC)
TODAY = today_iso_stockholm(NOW)
SINCE = add_days_iso(TODAY, -COLLECT_WINDOW_DAYS)


class Reads:
  """Every (statement, parameters) the collect ran."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.all: list[tuple[str, dict[str, Any]]] = []
    execute = session.execute

    async def recorded(statement: Any, params: Any = None, **kwargs: Any) -> Any:
      self.all.append((str(statement), params))
      return await execute(statement, params, **kwargs)

    monkeypatch.setattr(session, "execute", recorded)

  def of(self, table: str) -> list[tuple[str, dict[str, Any]]]:
    return [read for read in self.all if f"FROM {table} " in read[0]]


async def seed_suppliers(session: AsyncSession, company: UUID, user: User, count: int) -> None:
  await session.execute(
    text("""
      INSERT INTO suppliers (company_id, user_id, name, supplier_type, email)
      SELECT :c, :u, 'Leverantor' || n || ' AB', 'swedish_business', 'faktura@leverantor' || n || '.se' FROM generate_series(1, :n) n
    """),
    {"c": company, "u": user.id, "n": count},
  )


async def seed_documents(session: AsyncSession, company: UUID, user: User, count: int, created_at: str = "2026-06-01") -> None:
  await session.execute(
    text("""
      INSERT INTO invoice_inbox_items (company_id, user_id, email_from, extracted_data, created_at)
      SELECT :c, :u, 'noreply@vendor' || n || '.se', jsonb_build_object('supplier', jsonb_build_object('name', 'Vendor' || n)),
             CAST(CAST(:at AS text) AS timestamptz)
      FROM generate_series(1, :n) n
    """),
    {"c": company, "u": user.id, "n": count, "at": created_at},
  )


@pytest.mark.asyncio
class TestCollectCandidateDomains:
  async def test_reads_every_document_of_a_large_year_once_each_page_after_the_last_id_of_the_one_before(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    documents, suppliers = 2 * COLLECT_PAGE + 345, COLLECT_PAGE + 1
    await seed_documents(session, company, user, documents)
    await seed_documents(session, company, user, 1, created_at="2025-11-01")
    await seed_suppliers(session, company, user, suppliers)
    reads = Reads(session, monkeypatch)

    domains, counts = await collect_candidate_domains(session, NOW)

    assert (counts.documents, counts.suppliers) == (documents, suppliers)
    assert {f"vendor{n}.se" for n in range(1, documents + 1)} <= domains
    assert {f"leverantor{n}.se" for n in range(1, suppliers + 1)} <= domains
    pages = reads.of("invoice_inbox_items")
    ids = list((await session.execute(text("SELECT CAST(id AS text) FROM invoice_inbox_items WHERE created_at > '2025-12-01' ORDER BY id"))).scalars())
    # Keyset, never OFFSET: the first page has no lower id, each next one starts after the last.
    assert not any("OFFSET" in sql for sql, _ in pages)
    assert [params.get("after_id") for _, params in pages] == [None, ids[COLLECT_PAGE - 1], ids[2 * COLLECT_PAGE - 1]]
    assert {params["page"] for _, params in pages} == {COLLECT_PAGE}

  async def test_reads_the_bank_rows_two_weeks_at_a_time_over_the_year_each_row_in_the_year_once(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # One bank row a day for the year, a website in every third text, and a merchant name with a website on every fifth;
    # one row older than the year and one dated after today.
    rows = [
      {
        "c": company,
        "u": user.id,
        "date": date.fromisoformat(add_days_iso(TODAY, day)),
        "description": f"KORTKÖP SHOP{n}.SE" if n % 3 == 0 else f"KORTKÖP BUTIK {n}",
        "merchant": f"merchant{n}.io" if n % 5 == 0 else None,
      }
      for n, day in enumerate(range(-COLLECT_WINDOW_DAYS - 1, 4))
    ]
    await session.execute(
      text("""
        INSERT INTO transactions (company_id, user_id, date, description, merchant_name, amount, currency)
        VALUES (:c, :u, :date, :description, :merchant, -100, 'SEK')
      """),
      rows,
    )
    reads = Reads(session, monkeypatch)

    domains, counts = await collect_candidate_domains(session, NOW)

    in_year = [(n, r) for n, r in enumerate(rows) if r["date"].isoformat() >= SINCE]
    assert len(in_year) == len(rows) - 1
    assert counts.transactions == sum(1 for n, _ in in_year if n % 3 == 0 or n % 5 == 0)
    # A merchant name's own site wins over the text's; the row older than the year is not read.
    assert {"merchant5.io", "shop3.se", f"shop{len(rows) - 1 - (len(rows) - 1) % 3}.se"} <= domains
    assert not {"merchant0.io", "shop0.se"} & domains

    # The windows read are exactly bank_windows from the year's first day, each for the texts and for the merchant names.
    bank_reads = reads.of("transactions")
    assert [(params["from"], params.get("to"), "description ILIKE" in sql) for sql, params in bank_reads] == [
      (start, end, texts) for start, end in bank_windows(SINCE, TODAY) for texts in (True, False)
    ]
    assert not any("OFFSET" in sql for sql, _ in bank_reads)

  async def test_adds_the_static_domains_and_answers_only_them_without_rows(self, session: AsyncSession) -> None:
    domains, counts = await collect_candidate_domains(session, NOW)
    assert domains == set(static_domains())
    assert (counts.suppliers, counts.documents, counts.transactions) == (0, 0, 0)

  async def test_raises_the_database_error_instead_of_collecting_part_of_the_year(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_documents(session, company, user, 10)
    await session.execute(text("ALTER TABLE invoice_inbox_items RENAME COLUMN email_from TO gone"))
    with pytest.raises(DBAPIError, match="email_from"):
      await collect_candidate_domains(session, NOW)

  async def test_stops_rather_than_reading_the_same_page_for_ever_when_a_full_page_carries_no_id(self) -> None:
    async def page(_after_id: str | None) -> list[dict[str, Any]]:
      return [{"name": "x", "email": "a@b.se"}] * COLLECT_PAGE

    with pytest.raises(RuntimeError, match="no id to continue after"):
      await read_after_id(page)


def test_bank_windows_cover_the_year_from_its_first_day_in_contiguous_two_week_windows_the_last_one_open() -> None:
  windows = bank_windows(SINCE, TODAY)
  assert windows[0][0] == SINCE
  assert all(later[0] == earlier[1] for earlier, later in zip(windows, windows[1:], strict=False))
  assert all(end == add_days_iso(start, COLLECT_BANK_WINDOW_DAYS) for start, end in windows[:-1])
  start, end = windows[-1]
  assert end is None
  assert add_days_iso(TODAY, -COLLECT_BANK_WINDOW_DAYS) < start <= TODAY
  assert len(windows) == COLLECT_WINDOW_DAYS // COLLECT_BANK_WINDOW_DAYS + 1
