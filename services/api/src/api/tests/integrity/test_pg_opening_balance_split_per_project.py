"""Port of src/lib/import/opening-balance/__tests__/split-per-project.pg.test.ts ("Dela upp IB per projekt", #3313).

The books: 2025 opened with an untagged IB (1470 1000). During 2025 P1 booked 300 on 1470 (also tagged with a
kostnadsställe, which resets annually and must not carry), P2 500, and 100 landed untagged. 2026's IB was booked as one
line per account (1470 1900). P2 was archived after the year: a finished project still holding a balance.

1. open year: the split lands in the same verifikat (1470: P1 300, P2 500, untagged 1100), totals unchanged, the period
   link unchanged, one rättelse log row; a second run is a no-op;
2. locked year: the service refuses before writing, and the engine's inline rättelse refuses the same lines;
3. 120 projects on one account (121 new lines, over the 100 per call): two inline rättelser. With call 2 failing,
   the first run reports what call 1 applied and a rerun continues from there.

needs_stub: the service is import_export's (api.sie.service.preview_opening_balance_split /
split_opening_balances_per_project) and the rättelse is the engine's (api.bookkeeping.service.
correct_entry_lines_inline). Accounted ran the service over a pg-backed Supabase shim as the member; here it gets the
session under as_user. The failing second call is a patch of api.bookkeeping.service.correct_entry_lines_inline.
`ensure_company_dimensions` (ledger, python_service) is two inserts, so the seed writes the two system dimensions
itself.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import service as bookkeeping_service
from api.sie.service import preview_opening_balance_split, split_opening_balances_per_project
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from pytest_mock import MockerFixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  pytest.mark.needs_stub("api.sie.service.split_opening_balances_per_project"),
  pytest.mark.needs_stub("api.bookkeeping.service.correct_entry_lines_inline"),
]

MANY = 120


async def _ensure_company_dimensions(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
      VALUES (:c, 1, 'Kostnadsställe', true, true, 10), (:c, 6, 'Projekt', false, true, 20)
      ON CONFLICT (company_id, sie_dim_no) DO NOTHING
    """),
    {"c": company_id},
  )


async def _insert_account(session: AsyncSession, company_id: UUID, user_id: UUID, number: str, name: str) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, :n, :name, CAST(left(:n, 1) AS int), 'asset', 'debit') ON CONFLICT DO NOTHING
    """),
    {"u": user_id, "c": company_id, "n": number, "name": name},
  )


async def _insert_value(session: AsyncSession, company_id: UUID, sie_dim_no: int, code: str) -> None:
  await session.execute(
    text("""
      INSERT INTO dimension_values (company_id, dimension_id, code, name)
      SELECT :c, d.id, :code, 'Projekt ' || :code FROM dimensions d WHERE d.company_id = :c AND d.sie_dim_no = :dim
    """),
    {"c": company_id, "dim": sie_dim_no, "code": code},
  )


class _Seed:
  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
    self.session, self.user_id, self.company_id = session, user_id, company_id

  async def period(self, year: int) -> UUID:
    return await insert_fiscal_period(
      self.session, self.user_id, self.company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year)
    )

  async def entry(self, period_id: UUID, entry_date: date, voucher_number: int, lines: tuple[Line, ...], source_type: str = "manual") -> UUID:
    return await insert_posted_journal_entry(
      self.session,
      Seeded(self.user_id, self.company_id, period_id),
      voucher_number=voucher_number,
      lines=lines,
      entry_date=entry_date,
      source_type=source_type,
      fiscal_period_id=period_id,
    )

  async def set_ib(self, period_id: UUID, entry_id: UUID) -> None:
    await self.session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": period_id}
    )

  async def close(self, period_id: UUID) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": period_id})


async def _company(session: AsyncSession) -> _Seed:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await _ensure_company_dimensions(session, company_id)
  return _Seed(session, user_id, company_id)


async def _seed_books(session: AsyncSession) -> dict[str, Any]:
  s = await _company(session)
  for code, dim in (("P1", 6), ("P2", 6), ("K1", 1)):
    await _insert_value(session, s.company_id, dim, code)
  for number, name in (("1470", "Pågående arbeten"), ("1930", "Företagskonto"), ("2081", "Aktiekapital"), ("4010", "Inköp")):
    await _insert_account(session, s.company_id, s.user_id, number, name)
  fy2025, fy2026 = await s.period(2025), await s.period(2026)
  await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :a WHERE id = :b"), {"a": fy2025, "b": fy2026})

  ib2025 = await s.entry(fy2025, date(2025, 1, 1), 1, (Line("1470", debit_amount=1000), Line("2081", credit_amount=1000)), "opening_balance")
  await s.set_ib(fy2025, ib2025)
  await s.entry(
    fy2025,
    date(2025, 4, 1),
    2,
    (Line("1470", debit_amount=300, dimensions={"1": "K1", "6": "P1"}), Line("4010", credit_amount=300, dimensions={"1": "K1", "6": "P1"})),
  )
  await s.entry(fy2025, date(2025, 5, 1), 3, (Line("1470", debit_amount=500, dimensions={"6": "P2"}), Line("1930", credit_amount=500)))
  await s.entry(fy2025, date(2025, 6, 1), 4, (Line("1470", debit_amount=100), Line("1930", credit_amount=100)))
  await s.close(fy2025)

  ib2026 = await s.entry(
    fy2026,
    date(2026, 1, 1),
    1,
    (Line("1470", debit_amount=1900, line_description="IB 1470"), Line("2081", credit_amount=1900, line_description="IB 2081")),
    "opening_balance",
  )
  await s.set_ib(fy2026, ib2026)
  # P2 finished after the year; it still holds its 1470 balance.
  await session.execute(text("UPDATE dimension_values SET is_active = false WHERE company_id = :c AND code = 'P2'"), {"c": s.company_id})
  return {"user_id": s.user_id, "company_id": s.company_id, "fy2025": fy2025, "fy2026": fy2026, "ib2026": ib2026}


async def _seed_many_projects(session: AsyncSession) -> dict[str, Any]:
  """2025: MANY projects booked 10 each on 1470; 2026's IB untagged (1470 5000)."""
  s = await _company(session)
  await session.execute(
    text("""
      INSERT INTO dimension_values (company_id, dimension_id, code, name)
      SELECT :c, d.id, 'P' || lpad(g::text, 3, '0'), 'Projekt ' || g FROM dimensions d, generate_series(1, :n) g
       WHERE d.company_id = :c AND d.sie_dim_no = 6
    """),
    {"c": s.company_id, "n": MANY},
  )
  for number, name in (("1470", "Pågående arbeten"), ("1930", "Företagskonto"), ("2081", "Aktiekapital")):
    await _insert_account(session, s.company_id, s.user_id, number, name)
  fy2025, fy2026 = await s.period(2025), await s.period(2026)
  await session.execute(text("UPDATE fiscal_periods SET previous_period_id = :a WHERE id = :b"), {"a": fy2025, "b": fy2026})
  project_lines = tuple(Line("1470", debit_amount=10, dimensions={"6": f"P{i + 1:03d}"}) for i in range(MANY))
  await s.entry(fy2025, date(2025, 3, 1), 1, (*project_lines, Line("1930", credit_amount=MANY * 10)))
  await s.close(fy2025)
  ib2026 = await s.entry(
    fy2026,
    date(2026, 1, 1),
    1,
    (Line("1470", debit_amount=5000, line_description="IB 1470"), Line("2081", credit_amount=5000, line_description="IB 2081")),
    "opening_balance",
  )
  await s.set_ib(fy2026, ib2026)
  return {"user_id": s.user_id, "company_id": s.company_id, "fy2026": fy2026, "ib2026": ib2026}


async def _lines(session: AsyncSession, entry_id: UUID, account: str | None = None) -> list[dict[str, Any]]:
  rows = (
    await session.execute(
      text(f"""
        SELECT account_number, debit_amount, credit_amount, dimensions FROM journal_entry_lines
         WHERE journal_entry_id = :je {"AND account_number = :a" if account else ""}
      """),
      {"je": entry_id, "a": account},
    )
  ).mappings()
  return [dict(row) for row in rows]


def _nets_of(rows: list[dict[str, Any]], account: str) -> dict[str, Decimal]:
  out: dict[str, Decimal] = defaultdict(Decimal)
  for row in rows:
    if row["account_number"] != account:
      continue
    dims = row["dimensions"] or {}
    key = dims.get("6") or (str(dims) if dims else "")
    out[key] += row["debit_amount"] - row["credit_amount"]
  return dict(out)


async def test_splits_the_ib_verifikat_in_place_in_an_open_year_and_is_idempotent(session: AsyncSession) -> None:
  b = await _seed_books(session)
  async with as_user(session, b["user_id"], b["company_id"]):
    preview = await preview_opening_balance_split(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    assert preview["ok"] is True
    data = preview["data"]
    assert data["journal_entry_id"] == b["ib2026"]
    assert data["source_fiscal_period_id"] == b["fy2025"]
    assert data["source_period_closed"] is True
    assert data["accumulating_dimensions"] == ["6"]
    assert data["accounts_to_change"] == 1
    assert data["can_apply"] is True
    assert data["blocked"] is None
    assert data["unresolved_dimensions"] == []
    assert next(v for v in data["dimension_values"] if v["code"] == "P2")["is_active"] is False

    applied = await split_opening_balances_per_project(
      session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"], expected_fingerprint=data["fingerprint"]
    )
    assert applied["ok"] is True
    assert applied["data"]["applied"] is True
    assert applied["data"]["accounts_changed"] == ["1470"]
    assert applied["data"]["journal_entry_id"] == b["ib2026"]

    rows = await _lines(session, b["ib2026"])
    # The kostnadsställe tag resets annually: never carried. The archived P2 is.
    assert _nets_of(rows, "1470") == {"P1": 300, "P2": 500, "": 1100}
    assert _nets_of(rows, "2081") == {"": -1900}
    assert not any("1" in (row["dimensions"] or {}) for row in rows)

    # Same verifikat, still posted, still the year's IB.
    assert (await session.execute(text("SELECT opening_balance_entry_id FROM fiscal_periods WHERE id = :p"), {"p": b["fy2026"]})).scalar_one() == b["ib2026"]
    assert (await session.execute(text("SELECT status FROM journal_entries WHERE id = :e"), {"e": b["ib2026"]})).scalar_one() == "posted"

    # The struck line survives in the immutable who/when log.
    log_rows = (
      await session.execute(text("SELECT actor, struck_lines, added_lines FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": b["ib2026"]})
    ).all()
    assert len(log_rows) == 1
    assert log_rows[0][0] == b["user_id"]
    assert len(log_rows[0][1]) == 1
    assert len(log_rows[0][2]) == 3

    # Running it again changes nothing.
    again = await split_opening_balances_per_project(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    assert again["ok"] is True
    assert (again["data"]["applied"], again["data"]["accounts_changed"]) == (False, [])
    count = (await session.execute(text("SELECT count(*) FROM journal_entry_rattelse_log WHERE journal_entry_id = :e"), {"e": b["ib2026"]})).scalar_one()
    assert count == 1


async def test_is_refused_in_a_locked_year_by_the_service_and_by_the_engine(session: AsyncSession) -> None:
  b = await _seed_books(session)
  await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": b["fy2026"]})
  async with as_user(session, b["user_id"], b["company_id"]):
    preview = await preview_opening_balance_split(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    data = preview["data"]
    assert data["accounts_to_change"] == 1
    assert data["can_apply"] is False
    assert data["blocked"]["code"] == "OB_SPLIT_PERIOD_LOCKED"

    refused = await split_opening_balances_per_project(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    assert (refused["ok"], refused["code"]) == (False, "OB_SPLIT_PERIOD_LOCKED")

    # The engine is the last line: the same split lines through the inline rättelse.
    line_ids = list(
      (await session.execute(text("SELECT id FROM journal_entry_lines WHERE journal_entry_id = :e AND account_number = '1470'"), {"e": b["ib2026"]})).scalars()
    )
    with pytest.raises(Exception, match="stängd eller låst"):
      async with session.begin_nested():
        await bookkeeping_service.correct_entry_lines_inline(
          session,
          b["company_id"],
          b["ib2026"],
          line_ids,
          [
            {"account_number": "1470", "debit_amount": 300, "credit_amount": 0, "dimensions": {"6": "P1"}},
            {"account_number": "1470", "debit_amount": 1600, "credit_amount": 0, "dimensions": {}},
          ],
          b["user_id"],
        )
  assert _nets_of(await _lines(session, b["ib2026"]), "1470") == {"": 1900}


async def test_splits_120_projects_over_two_inline_rattelser_and_a_rerun_finishes_it(session: AsyncSession, mocker: MockerFixture) -> None:
  b = await _seed_many_projects(session)
  real = bookkeeping_service.correct_entry_lines_inline
  calls = 0

  async def failing_second_call(*args: Any, **kwargs: Any) -> dict[str, Any]:
    # The second inline rättelse fails (a statement timeout); call 1 has already applied.
    nonlocal calls
    calls += 1
    if calls == 2:
      raise TimeoutError("canceling statement due to statement timeout")
    return await real(*args, **kwargs)

  async with as_user(session, b["user_id"], b["company_id"]):
    mocker.patch.object(bookkeeping_service, "correct_entry_lines_inline", failing_second_call)
    first = await split_opening_balances_per_project(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    mocker.stopall()
    assert first["ok"] is False
    assert first["code"] == "OB_SPLIT_FAILED"
    assert first["details"]["accounts_changed"] == ["1470"]
    assert first["partialPostedIds"] == {"journal_entry_id": b["ib2026"], "accounts_changed": "1470"}

    # In between: 99 project lines plus an interim remainder, still 5000 in total.
    between = await _lines(session, b["ib2026"], "1470")
    assert len(between) == 100
    assert sum(_nets_of(between, "1470").values()) == 5000

    # The rerun keeps those 99 lines and continues from the remainder.
    rerun = await split_opening_balances_per_project(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    assert rerun["ok"] is True
    assert (rerun["data"]["applied"], rerun["data"]["lines_struck"], rerun["data"]["lines_added"]) == (True, 1, 22)

    expected = {f"P{i + 1:03d}": Decimal(10) for i in range(MANY)} | {"": Decimal(3800)}
    assert _nets_of(await _lines(session, b["ib2026"], "1470"), "1470") == expected
    added = list(
      (
        await session.execute(
          text("SELECT jsonb_array_length(added_lines) FROM journal_entry_rattelse_log WHERE journal_entry_id = :e ORDER BY 1"), {"e": b["ib2026"]}
        )
      ).scalars()
    )
    assert added == [22, 100]

    again = await split_opening_balances_per_project(session, b["company_id"], b["user_id"], fiscal_period_id=b["fy2026"])
    assert (again["ok"], again["data"]["applied"]) == (True, False)
