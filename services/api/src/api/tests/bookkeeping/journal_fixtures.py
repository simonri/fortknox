"""Helpers for the verifikat route tests (bookkeeping.api.02): a ledger for the test user's active company, posted
entries with the chain columns a test needs, and `replace` for the service functions the TS tests mocked."""

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, commit_checks, insert_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Calls:
  args: list[tuple[Any, ...]] = field(default_factory=list)
  kwargs: list[dict[str, Any]] = field(default_factory=list)


def replace(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *, returns: Any = None, raises: BaseException | None = None) -> Calls:
  """vi.mocked(fn).mockResolvedValue / mockRejectedValue for an async service function."""
  calls = Calls()

  async def fake(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if raises is not None:
      raise raises
    return returns

  monkeypatch.setattr(module, name, fake)
  return calls


async def ledger(session: AsyncSession, user: User, company: UUID, *accounts: str) -> Seeded:
  """An open 2026 räkenskapsår and chart rows (1930, 3001, 6110 and `accounts`) for the user's active company."""
  period_id = await insert_period(session, company, user.id, "2026-01-01", "2026-12-31", name="2026")
  await insert_accounts(session, company, user.id, *dict.fromkeys(("1510", "1930", "2440", "3001", "6110", *accounts)))
  return Seeded(user.id, company, period_id)


async def entry(
  session: AsyncSession,
  s: Seeded,
  *,
  number: int,
  status: str = "posted",
  series: str = "A",
  entry_date: str = "2026-06-01",
  description: str = "Test entry",
  source_type: str = "manual",
  source_id: UUID | None = None,
  amount: int = 1000,
  lines: tuple[Line, ...] | None = None,
  **links: UUID | None,
) -> UUID:
  """An entry with its lines, then (unless a draft) draft -> posted with every accounting guard on. `links` sets
  reverses_id / correction_of_id on the draft header."""
  entry_id = uuid4()
  cols = {k: v for k, v in links.items() if v is not None}
  await session.execute(
    text(f"""
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                   source_type, source_id, status, bank_booking_context{"".join(", " + k for k in cols)})
      VALUES (:id, :u, :c, :fp, :n, :s, :d, :desc, :st, :sid, 'draft', CAST(:bbc AS jsonb){"".join(", :" + k for k in cols)})
    """),
    {
      "id": entry_id,
      "u": s.user_id,
      "c": s.company_id,
      "fp": s.fiscal_period_id,
      "n": number if status != "draft" else 0,
      "s": series,
      "d": date.fromisoformat(entry_date),
      "desc": description,
      "st": source_type,
      "sid": source_id,
      "bbc": json.dumps([]),
      **cols,
    },
  )
  await insert_lines(session, entry_id, lines or (Line("1930", debit_amount=amount), Line("3001", credit_amount=amount)))
  if status != "draft":
    await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
    await commit_checks(session)
    # The number is taken, as next_voucher_number would have taken it.
    await session.execute(
      text("""
        INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :fp, :s, :n)
        ON CONFLICT (company_id, fiscal_period_id, voucher_series) DO UPDATE SET last_number = GREATEST(voucher_sequences.last_number, EXCLUDED.last_number)
      """),
      {"c": s.company_id, "u": s.user_id, "fp": s.fiscal_period_id, "s": series, "n": number},
    )
  return entry_id
