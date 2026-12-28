"""Resultat across two dimensions: dimension A's values as rows, dimension B's as columns, one amount per cell (port of
src/lib/reports/dimension-cross.ts, ported early by reports.api.04).

It reconciles by construction, as the per-dimension report does: the total is the resultatrapport's own rows and sign over the
measure's accounts, every tagged cell is the rounded sum of the lines that carry its two tags, and the untagged x untagged cell is
the total less every other cell. The cells therefore sum to the resultatrapport exactly, and swapping the axes transposes the
matrix."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.result_account_ranges import RESULTATKONTO_FIRST, RESULTATKONTO_LAST
from api.bookkeeping.rows import pg_error_code
from api.common.db_error import db_error
from api.common.invariants.account_number import is_account_number
from api.dimensions.cross_report import get_dimension_cross_buckets, get_dimension_cross_lines
from api.money import round_ore
from api.parties.collation import sv_key
from api.reports.dimension_pnl import default_dimension_name, is_sie_dim_no, normalize_code
from api.reports.repository import ReportRepository
from api.reports.result_rows import resultatrapport_rows, signed_amount

_ZERO = Decimal(0)
# The table or the function is not in this database yet.
_NOT_IN_DATABASE = frozenset(("42P01", "42883"))

DIMENSION_CROSS_LINES_PAGE = 200


@dataclass(frozen=True, slots=True, kw_only=True)
class DimensionCrossScope:
  """The axes, the measure's inclusive account range inside 3000-8999 (both or neither, the whole result by default) and the
  resultatrapport's window, each bound the period's own when left out. Callers validate the window against the period."""

  dim_a: str
  dim_b: str
  account_from: str | None = None
  account_to: str | None = None
  from_date: str | None = None
  to_date: str | None = None


def dimension_cross_axes_error(dim_a: str | None, dim_b: str | None, account_from: str | None = None, account_to: str | None = None) -> str | None:
  """dimensionCrossAxesError: why the axes or the measure are refused, in Swedish; None when valid. Every door checks them here."""
  if not dim_a or not is_sie_dim_no(dim_a) or not dim_b or not is_sie_dim_no(dim_b):
    return "dim_a och dim_b måste vara SIE-dimensionsnummer."
  if dim_a == dim_b:
    return "dim_a och dim_b måste vara två olika dimensioner."
  if account_from is None and account_to is None:
    return None
  if account_from is None or account_to is None:
    return "account_from och account_to anges tillsammans."
  if not is_account_number(account_from) or not is_account_number(account_to):
    return "account_from och account_to måste vara fyrsiffriga kontonummer."
  if account_from < RESULTATKONTO_FIRST or account_to > RESULTATKONTO_LAST:
    return "Kontointervallet måste ligga inom resultatkontona 3000-8999."
  return "account_from får inte vara efter account_to." if account_from > account_to else None


class DimensionCrossNotReadyError(Exception):
  """The report's tables are not in the database yet: the code shipped before its migration."""

  code = "REPORT_NOT_READY"
  name = "DimensionCrossNotReadyError"

  def __init__(self) -> None:
    super().__init__("The dimension cross report is not available in this database yet")


def _checked(scope: DimensionCrossScope) -> None:
  # Every door validates, but the generators are public: guard here too.
  invalid = dimension_cross_axes_error(scope.dim_a, scope.dim_b, scope.account_from, scope.account_to)
  if invalid:
    raise ValueError(invalid)


def _failed(error: DBAPIError, message: str) -> Exception:
  return DimensionCrossNotReadyError() if pg_error_code(error) in _NOT_IN_DATABASE else db_error(error, message)


def _day(value: str | None) -> date | None:
  return date.fromisoformat(value) if value else None


async def generate_dimension_cross(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, scope: DimensionCrossScope) -> dict[str, Any]:
  """generateDimensionCross: the DimensionCrossReport of the activity inside the scope's window."""
  _checked(scope)
  dim_a, dim_b = scope.dim_a, scope.dim_b
  period = await ReportRepository(session).fiscal_period(company_id, str(fiscal_period_id))
  if period is None:
    raise LookupError("Fiscal period not found")

  pnl_rows = await resultatrapport_rows(session, company_id, fiscal_period_id, from_date=scope.from_date, to_date=scope.to_date)
  try:
    buckets = await get_dimension_cross_buckets(
      session, UUID(str(company_id)), UUID(str(fiscal_period_id)), dim_a, dim_b, _day(scope.from_date), _day(scope.to_date)
    )
  except DBAPIError as error:
    raise _failed(error, "get_dimension_cross_buckets failed") from error
  dimension_names, value_names = await _registry(session, company_id, (dim_a, dim_b))

  # Without a range every result row counts, exactly the rows the resultatrapport sums; a range keeps the accounts inside it.
  first, last = scope.account_from or RESULTATKONTO_FIRST, scope.account_to or RESULTATKONTO_LAST
  measured = [row for row in pnl_rows if scope.account_from is None or first <= row["account_number"] <= last]
  accounts = {row["account_number"] for row in measured}
  total = round_ore(sum((signed_amount(row) for row in measured), _ZERO))

  cells: defaultdict[tuple[str | None, str | None], Decimal] = defaultdict(Decimal)
  for bucket in buckets:
    key = (normalize_code(bucket["code_a"]), normalize_code(bucket["code_b"]))
    # Neither tag after trimming: part of the untagged x untagged remainder.
    if bucket["account_number"] in accounts and key != (None, None):
      cells[key] += bucket["credit"] - bucket["debit"]
  cells = defaultdict(Decimal, {key: round_ore(value) for key, value in cells.items()})
  seen_a, seen_b = {a for a, _ in cells}, {b for _, b in cells}
  remainder = round_ore(total - sum(cells.values(), _ZERO))
  if abs(remainder) >= Decimal("0.005"):
    seen_a.add(None)
    seen_b.add(None)
  cells[(None, None)] = remainder

  rows, columns = await _ordered(session, seen_a), await _ordered(session, seen_b)
  matrix = [[cells.get((a, b), _ZERO) for b in columns] for a in rows]

  def dimension(number: str) -> dict[str, str]:
    return {"sie_dim_no": number, "name": dimension_names.get(number, default_dimension_name(number))}

  def values(number: str, codes: list[str | None]) -> list[dict[str, str | None]]:
    return [{"code": code, "name": None if code is None else value_names.get((number, code))} for code in codes]

  return {
    "dim_a": dimension(dim_a),
    "dim_b": dimension(dim_b),
    "accounts": {"from": first, "to": last},
    "rows": values(dim_a, rows),
    "columns": values(dim_b, columns),
    "cells": matrix,
    "row_totals": [round_ore(sum(row, _ZERO)) for row in matrix],
    "column_totals": [round_ore(sum((row[i] for row in matrix), _ZERO)) for i in range(len(columns))],
    "total": total,
    "period": {"start": scope.from_date or period["period_start"], "end": scope.to_date or period["period_end"]},
  }


def dimension_cross_measure_note(report: Mapping[str, Any]) -> str:
  """dimensionCrossMeasureNote: what the cells sum, for the exports' header. Stays Swedish (report surface)."""
  first, last = report["accounts"]["from"], report["accounts"]["to"]
  whole = (first, last) == (RESULTATKONTO_FIRST, RESULTATKONTO_LAST)
  return "Belopp: resultatet, konto 3000-8999" if whole else f"Belopp: konto {first}-{last}"


async def _ordered(session: AsyncSession, codes: set[str | None]) -> list[str | None]:
  """The codes in Swedish order, the untagged row or column last."""
  tagged = [code for code in codes if code is not None]
  return [*sorted(tagged, key=await sv_key(tagged, session)), *([None] if None in codes else [])]


async def _registry(session: AsyncSession, company_id: UUID | str, dims: tuple[str, str]) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
  """The dimensions' names, and their values' names by (dimension, code). Read-only: it never seeds. Archived values keep their
  names."""
  rows = await session.execute(
    text("""
      SELECT d.sie_dim_no, d.name AS dimension_name, v.code, v.name
      FROM dimensions d
      LEFT JOIN dimension_values v ON v.dimension_id = d.id AND v.company_id = d.company_id
      WHERE d.company_id = CAST(:c AS uuid) AND d.sie_dim_no IN :dims
    """).bindparams(bindparam("dims", expanding=True)),
    {"c": str(company_id), "dims": [int(number) for number in dims]},
  )
  dimension_names: dict[str, str] = {}
  names: dict[tuple[str, str], str] = {}
  for row in rows:
    number = str(row.sie_dim_no)
    dimension_names[number] = row.dimension_name
    if row.code is not None:
      names[(number, row.code)] = row.name
  return dimension_names, names


@dataclass(frozen=True, slots=True)
class DimensionCrossCursor:
  date: str
  voucher_number: int
  line_id: str


async def fetch_dimension_cross_lines(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  scope: DimensionCrossScope,
  *,
  code_a: str | None,
  code_b: str | None,
  after: DimensionCrossCursor | None = None,
  limit: int | None = None,
) -> dict[str, Any]:
  """fetchDimensionCrossLines: the lines one cell sums, a page at a time, in line order: the cell's entry set and accounts, the
  codes compared trimmed, a None code the untagged row or column. `next` continues the page."""
  _checked(scope)
  try:
    page = await get_dimension_cross_lines(
      session,
      UUID(str(company_id)),
      UUID(str(fiscal_period_id)),
      scope.dim_a,
      normalize_code(code_a),
      scope.dim_b,
      normalize_code(code_b),
      scope.account_from,
      scope.account_to,
      _day(scope.from_date),
      _day(scope.to_date),
      _day(after.date) if after else None,
      after.voucher_number if after else None,
      UUID(after.line_id) if after else None,
      DIMENSION_CROSS_LINES_PAGE if limit is None else limit,
    )
  except DBAPIError as error:
    raise _failed(error, "get_dimension_cross_lines failed") from error
  lines, has_more = page["lines"], page["has_more"]
  last = lines[-1] if lines else None
  return {
    "lines": lines,
    "has_more": has_more,
    "next": {"after_date": last["entry_date"], "after_voucher": last["voucher_number"], "after_line": last["line_id"]} if has_more and last else None,
  }
