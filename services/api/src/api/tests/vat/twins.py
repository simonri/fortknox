"""The momsdeklaration's two reads beside Accounted's own SQL (accounted_vat_totals.sql, pg_temp twins the `accounted_sql`
fixture creates): every answer a suite asks for is compared with the twin's, with the company's ledger summaries built (a new
company starts built) and not built."""

from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from api.vat.service import get_vat_declaration_totals, get_vat_ruta_source_lines
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SEPARATOR = "-- @@statement"


async def create_twins(session: AsyncSession, name: str = "accounted_vat_totals.sql") -> None:
  connection = await session.connection()
  for statement in (Path(__file__).parent / name).read_text().split(SEPARATOR):
    await connection.exec_driver_sql(statement)


async def skattekonto_shape_accounts(session: AsyncSession, company_id: UUID) -> list[str]:
  return (await session.execute(text("SELECT pg_temp.skattekonto_shape_accounts(:c)"), {"c": company_id})).scalar_one()


async def vat_invoice_deferral_shares(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM pg_temp.vat_invoice_deferral_shares(:c)"), {"c": company_id})
  return [dict(row) for row in rows.mappings()]


async def _on_both_paths[T](session: AsyncSession, company_id: UUID, read: Callable[[], Awaitable[T]], twin: Callable[[], Awaitable[T]]) -> T:
  """The port's answer, equal to Accounted's SQL on both paths: the ledger summaries, and the journal lines."""
  ready = text("SELECT EXISTS (SELECT 1 FROM ledger_account_days_companies WHERE company_id = :c)")
  assert (await session.execute(ready, {"c": company_id})).scalar_one()
  answers = []
  for built in (True, False):
    if not built:
      await session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": company_id})
    answers.append(await read())
    assert answers[-1] == await twin()
  await session.execute(text("INSERT INTO ledger_account_days_companies (company_id) VALUES (:c)"), {"c": company_id})
  assert answers[0] == answers[1]
  return answers[0]


async def sql_totals(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta: list[str],
  net: list[str],
  name: str = "get_vat_declaration_totals",
) -> dict[str, Any]:
  result = await session.execute(
    text(f"SELECT pg_temp.{name}(:c, :start, :end, CAST(:all AS text[]), CAST(:ruta AS text[]), CAST(:net AS text[]))"),
    {"c": company_id, "start": start, "end": end, "all": accounts, "ruta": ruta, "net": net},
  )
  payload: dict[str, Any] = result.scalar_one()
  payload["totals"] = [{**t, "debit": Decimal(str(t["debit"])), "credit": Decimal(str(t["credit"]))} for t in payload["totals"]]
  return payload


async def totals_of(session: AsyncSession, company_id: UUID, start: date, end: date, accounts: list[str], ruta: list[str], net: list[str]) -> dict[str, Any]:
  return await _on_both_paths(
    session,
    company_id,
    lambda: get_vat_declaration_totals(session, company_id, start, end, accounts, ruta, net),
    lambda: sql_totals(session, company_id, start, end, accounts, ruta, net),
  )


type Cursor = tuple[date, int | None, UUID | None, UUID | None]


async def sql_lines(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta: list[str],
  net: list[str],
  cursor: Cursor | None = None,
  limit: int | None = 501,
  name: str = "get_vat_ruta_source_lines",
) -> list[dict[str, Any]]:
  day, number, entry, line = cursor or (None, None, None, None)
  rows = await session.execute(
    text(f"""
      SELECT * FROM pg_temp.{name}(
        :c, :start, :end, CAST(:accounts AS text[]), CAST(:ruta AS text[]), CAST(:net AS text[]),
        CAST(:day AS date), CAST(:number AS integer), CAST(:entry AS uuid), CAST(:line AS uuid), CAST(:limit AS integer))
    """),
    {
      "c": company_id,
      "start": start,
      "end": end,
      "accounts": accounts,
      "ruta": ruta,
      "net": net,
      "day": day,
      "number": number,
      "entry": entry,
      "line": line,
      "limit": limit,
    },
  )
  return [dict(row) for row in rows.mappings()]


async def lines_of(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta: list[str],
  net: list[str],
  cursor: Cursor | None = None,
  limit: int | None = 501,
) -> list[dict[str, Any]]:
  return await _on_both_paths(
    session,
    company_id,
    lambda: get_vat_ruta_source_lines(session, company_id, start, end, accounts, ruta, net, *(cursor or (None, None, None, None)), limit=limit),
    lambda: sql_lines(session, company_id, start, end, accounts, ruta, net, cursor, limit),
  )


def balances(payload: dict[str, Any]) -> dict[str, tuple[Decimal, Decimal]]:
  return {t["account_number"]: (t["debit"], t["credit"]) for t in payload["totals"]}


def balance_of(payload: dict[str, Any], account: str) -> tuple[Decimal, Decimal]:
  return balances(payload).get(account, (Decimal(0), Decimal(0)))


def shaped(payload: dict[str, Any]) -> set[UUID]:
  return {UUID(entry["id"]) for entry in payload["settlement_shaped_entries"]}


async def drill_down_agrees(
  session: AsyncSession, company_id: UUID, payload: dict[str, Any], start: date, end: date, accounts: list[str], ruta: list[str], net: list[str]
) -> None:
  """The drill-down lists exactly what the figure sums, account by account."""
  for account in accounts:
    lines = await lines_of(session, company_id, start, end, [account], ruta, net)
    listed = (sum((line["debit_amount"] for line in lines), Decimal(0)), sum((line["credit_amount"] for line in lines), Decimal(0)))
    assert listed == balance_of(payload, account), account
