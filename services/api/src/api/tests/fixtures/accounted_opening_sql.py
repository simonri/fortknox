"""Accounted's own SQL behind the trial balance, standing in for the ports closing and import_export still owe:
compute_prior_opening_balances, year_end_chain_entry_ids and result_closing_entry_ids run from the pinned schema dump as
pg_temp functions, created on first use in the test's session."""

import json
import re
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import trial_balance_aggregates
from api.closing import service as closing_service
from api.migration_providers import service as migration_service
from api.tests.parties.owner_fakes import fake_if_stubbed
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SCHEMA = Path(__file__).resolve().parents[6] / "docs/port/schema/accounted_public_schema.sql"
_FUNCTIONS = (
  "ledger_account_days_ready",
  "result_closing_account",
  "prior_opening_balance_lines",
  "compute_prior_opening_balances",
  "result_closing_entry_ids",
  "year_end_chain_entry_ids",
)


async def _create(session: AsyncSession) -> None:
  await create_accounted_sql(session, _FUNCTIONS)


async def create_accounted_sql(session: AsyncSession, names: Sequence[str]) -> None:
  """These functions of Accounted's schema as pg_temp functions calling each other, unless the last one is there already."""
  if (await session.execute(text("SELECT to_regproc(:name) IS NOT NULL"), {"name": f"pg_temp.{names[-1]}"})).scalar_one():
    return
  schema = _SCHEMA.read_text()
  connection = await session.connection()
  for name in names:
    found = re.search(rf"CREATE FUNCTION public\.{name}\(.*?\$\$;", schema, re.S)
    assert found is not None, name
    statement = re.sub(rf"\bpublic\.({'|'.join(names)})\(", r"pg_temp.\1(", found[0])
    await connection.exec_driver_sql(statement)


async def compute_prior_opening_balances(
  session: AsyncSession, company_id: Any, period_start: Any, dimensions: dict[str, str] | None = None
) -> list[dict[str, Any]]:
  await _create(session)
  rows = await session.execute(
    text("SELECT account_number, debit, credit FROM pg_temp.compute_prior_opening_balances(CAST(:c AS uuid), :start, CAST(:dims AS jsonb))"),
    {"c": str(company_id), "start": date.fromisoformat(str(period_start)), "dims": json.dumps(dimensions) if dimensions else None},
  )
  return [dict(row) for row in rows.mappings()]


async def _entry_ids(session: AsyncSession, function: str, company_id: Any, fiscal_period_id: Any) -> list[Any]:
  await _create(session)
  answer = await session.execute(text(f"SELECT pg_temp.{function}(CAST(:c AS uuid), CAST(:p AS uuid))"), {"c": str(company_id), "p": str(fiscal_period_id)})
  return answer.scalar_one() or []


async def year_end_chain_entry_ids(session: AsyncSession, company_id: Any, fiscal_period_id: Any) -> list[Any]:
  return await _entry_ids(session, "year_end_chain_entry_ids", company_id, fiscal_period_id)


async def result_closing_entry_ids(session: AsyncSession, company_id: Any, fiscal_period_id: Any) -> list[Any]:
  return await _entry_ids(session, "result_closing_entry_ids", company_id, fiscal_period_id)


def use_accounted_opening_sql(monkeypatch: pytest.MonkeyPatch) -> None:
  """Each while its owner's stub raises."""
  fake_if_stubbed(monkeypatch, migration_service, "compute_prior_opening_balances", compute_prior_opening_balances)
  for name, twin in (("year_end_chain_entry_ids", year_end_chain_entry_ids), ("result_closing_entry_ids", result_closing_entry_ids)):
    fake_if_stubbed(monkeypatch, closing_service, name, twin)
    monkeypatch.setattr(trial_balance_aggregates, name, getattr(closing_service, name))
