"""Accounted's own SQL behind the trial balance, standing in for the port import_export still owes: compute_prior_opening_balances
runs from the pinned schema dump as a pg_temp function, created on first use in the test's session."""

import json
import re
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest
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
    # OR REPLACE: the VAT twins (tests/vat/twins.py) carry ledger_account_days_ready too.
    created = found[0].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    statement = re.sub(rf"\bpublic\.({'|'.join(names)})\(", r"pg_temp.\1(", created)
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


def use_accounted_opening_sql(monkeypatch: pytest.MonkeyPatch) -> None:
  """While its owner's stub raises."""
  fake_if_stubbed(monkeypatch, migration_service, "compute_prior_opening_balances", compute_prior_opening_balances)
