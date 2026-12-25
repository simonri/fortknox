"""Resultat per projekt / kostnadsställe: a P&L matrix over one SIE dimension, its values as columns (port of
src/lib/reports/dimension-pnl.ts and dimension-pnl-measure.ts).

It reconciles by construction: Totalt is the resultatrapport's own rows and sign for the window, and "(Utan dimension)" is what
is left of Totalt after the tagged columns, so the columns sum exactly to the resultatrapport."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.dimensions.cross_report import get_dimension_pnl_buckets
from api.money import round_ore
from api.parties.collation import sv_key
from api.reports.report_budget import LoadedReportBudget, load_report_budget
from api.reports.result_rows import RESULT_CLASS_LABELS, resultatrapport_rows, signed_amount

_ZERO = Decimal(0)
_VISIBLE = Decimal("0.005")
_SIE_DIM_NO = re.compile(r"[1-9][0-9]{0,3}")

DimensionPnlMeasure = Literal["actual", "budget", "deviation"]


def is_sie_dim_no(value: str) -> bool:
  return _SIE_DIM_NO.fullmatch(value) is not None


async def generate_dimension_pnl(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  sie_dim_no: str,
  *,
  from_date: str | None = None,
  to_date: str | None = None,
  budget_id: str | None = None,
) -> dict[str, Any]:
  """generateDimensionPnl: the DimensionPnlReport of the activity inside [from_date, to_date], each bound the period's own when
  left out. With `budget_id` each column gets the budget lines tagged with its value, "(Utan dimension)" those without a tag on
  this dimension, Totalt every line; a value or account with a budget but nothing booked gets its column or row."""
  if not is_sie_dim_no(sie_dim_no):
    raise ValueError("sieDimNo must be a positive SIE dimension number")
  found = (
    await session.execute(
      text("SELECT period_start, period_end FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"p": str(fiscal_period_id), "c": str(company_id)},
    )
  ).one_or_none()
  if found is None:
    raise LookupError("Fiscal period not found")
  period_start, period_end = found.period_start.isoformat(), found.period_end.isoformat()
  start, end = from_date or period_start, to_date or period_end

  pnl_rows = await resultatrapport_rows(session, company_id, fiscal_period_id, from_date=from_date, to_date=to_date)
  tagged = await _tagged_amounts(session, company_id, fiscal_period_id, sie_dim_no, from_date, to_date, {r["account_number"] for r in pnl_rows})
  budget: LoadedReportBudget | None = None
  if budget_id:
    budget = await load_report_budget(
      session,
      company_id,
      budget_id=budget_id,
      fiscal_period_id=fiscal_period_id,
      period_start=period_start,
      period_end=period_end,
      from_date=start,
      to_date=end,
      group_dim=sie_dim_no,
    )
  applied = budget if budget is not None and budget.info["applied"] else None
  dimension_name, value_names = await _registry_names(session, company_id, sie_dim_no)

  codes_seen = {code for by_code in tagged.values() for code in by_code}
  if applied:
    codes_seen |= {code for by_code in applied.by_account_code.values() for code in by_code if code}
  codes = sorted(codes_seen, key=await sv_key(codes_seen, session))

  # Budget-only accounts join the ledger's rows with nothing booked.
  sources = [(r["account_number"], r["account_name"], r["account_class"], signed_amount(r)) for r in pnl_rows]
  if applied:
    booked = {r["account_number"] for r in pnl_rows}
    sources += [(account, applied.account_names.get(account, ""), int(account[0]), _ZERO) for account in applied.by_account if account not in booked]

  account_rows: list[dict[str, Any]] = []
  classes: dict[str, int | None] = {}
  any_untagged = False
  for account, name, account_class, signed in sources:
    total = round_ore(signed)
    by_code = tagged.get(account, {})
    values = [round_ore(by_code.get(code, _ZERO)) for code in codes]
    values.append(round_ore(total - sum(values, _ZERO)))
    row: dict[str, Any] = {"account_number": account, "account_name": name, "values": values, "total": total}
    if applied:
      budget_by_code = applied.by_account_code.get(account, {})
      row["budget_values"] = [budget_by_code.get(code, _ZERO) for code in (*codes, "")]
      row["budget_total"] = applied.by_account.get(account, _ZERO)
    budget_values = row.get("budget_values", [])
    any_untagged = any_untagged or any(abs(cells[-1]) >= _VISIBLE for cells in (values, budget_values) if cells)
    # Values that cancel out over the columns (+1000 on one home, -1000 on another) still have columns to show.
    if all(abs(v) < _VISIBLE for v in (total, *values, *budget_values, row.get("budget_total", _ZERO))):
      continue
    account_rows.append(row)
    classes[account] = account_class

  if not any_untagged:
    for row in account_rows:
      for key in ("values", "budget_values"):
        if key in row:
          row[key] = row[key][:-1]
  column_count = len(codes) + any_untagged

  groups = []
  for klass, label in RESULT_CLASS_LABELS.items():
    rows = sorted((r for r in account_rows if classes[r["account_number"]] == klass), key=lambda r: r["account_number"])
    if not rows:
      continue
    group = {
      "class": klass,
      "class_label": label,
      "rows": rows,
      "subtotals": _column_sums(rows, "values", column_count),
      "subtotal_total": round_ore(sum((r["total"] for r in rows), _ZERO)),
    }
    if applied:
      group["budget_subtotals"] = _column_sums(rows, "budget_values", column_count)
      group["budget_subtotal_total"] = round_ore(sum((r["budget_total"] for r in rows), _ZERO))
    groups.append(group)

  report: dict[str, Any] = {
    "dimension": {"sie_dim_no": sie_dim_no, "name": dimension_name or default_dimension_name(sie_dim_no)},
    "columns": [*({"code": code, "name": value_names.get(code)} for code in codes), *([{"code": None, "name": None}] if any_untagged else [])],
    "groups": groups,
    "net_per_column": _column_sums(account_rows, "values", column_count),
    # Computed as the resultatrapport computes its net: the rounded sum of signed_amount over the same rows.
    "net_total": round_ore(sum((signed_amount(r) for r in pnl_rows), _ZERO)),
    "period": {"start": start, "end": end},
  }
  if budget:
    report["budget"] = budget.info
  if applied:
    report["budget_net_per_column"] = _column_sums(account_rows, "budget_values", column_count)
    report["budget_net_total"] = round_ore(sum((r["budget_total"] for r in account_rows), _ZERO))
  return report


def dimension_pnl_measure(report: dict[str, Any], measure: DimensionPnlMeasure) -> dict[str, Any]:
  """dimensionPnlMeasure: the same matrix as Utfall, Budget or Avvikelse (utfall minus budget, positive a better result)."""
  if measure == "actual" or not (report.get("budget") or {}).get("applied"):
    return report

  def one(actual: Decimal, budget: Decimal | None) -> Decimal:
    return (budget or _ZERO) if measure == "budget" else round_ore(actual - (budget or _ZERO))

  def many(actual: Sequence[Decimal], budget: Sequence[Decimal] | None) -> list[Decimal]:
    return [one(value, budget[i] if budget and i < len(budget) else None) for i, value in enumerate(actual)]

  return {
    **report,
    "groups": [
      {
        **group,
        "rows": [
          {**row, "values": many(row["values"], row.get("budget_values")), "total": one(row["total"], row.get("budget_total"))} for row in group["rows"]
        ],
        "subtotals": many(group["subtotals"], group.get("budget_subtotals")),
        "subtotal_total": one(group["subtotal_total"], group.get("budget_subtotal_total")),
      }
      for group in report["groups"]
    ],
    "net_per_column": many(report["net_per_column"], report.get("budget_net_per_column")),
    "net_total": one(report["net_total"], report.get("budget_net_total")),
  }


def default_dimension_name(sie_dim_no: str) -> str:
  return {"1": "Kostnadsställe", "6": "Projekt"}.get(sie_dim_no, f"Dimension {sie_dim_no}")


def normalize_code(raw: str | None) -> str | None:
  """normalizeCode: trimmed and non-empty, the canonical form of a line's tag."""
  return (raw or "").strip() or None


def _column_sums(rows: Sequence[Mapping[str, Any]], key: str, count: int) -> list[Decimal]:
  return [round_ore(sum((r[key][i] for r in rows), _ZERO)) for i in range(count)]


async def _tagged_amounts(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, dim_no: str, from_date: str | None, to_date: str | None, accounts: set[str]
) -> dict[str, dict[str, Decimal]]:
  """Account -> value -> credit minus debit, over the entries the trial balance behind Totalt sums. Only that balance's P&L accounts
  count."""
  first, last = (date.fromisoformat(day) if day else None for day in (from_date, to_date))
  try:
    buckets = await get_dimension_pnl_buckets(session, UUID(str(company_id)), UUID(str(fiscal_period_id)), dim_no, first, last)
  except DBAPIError as error:
    raise db_error(error, "get_dimension_pnl_buckets failed") from error
  amounts: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
  for bucket in buckets:
    code = normalize_code(bucket["code"])
    if code and bucket["account_number"] in accounts:
      amounts[bucket["account_number"]][code] += bucket["credit"] - bucket["debit"]
  return amounts


async def _registry_names(session: AsyncSession, company_id: UUID | str, sie_dim_no: str) -> tuple[str | None, dict[str, str]]:
  """The dimension's name and its values' names by code. Read-only: it never seeds the registry."""
  rows = (
    await session.execute(
      text("""
        SELECT d.name AS dimension_name, v.code, v.name
        FROM dimensions d
        LEFT JOIN dimension_values v ON v.dimension_id = d.id AND v.company_id = d.company_id
        WHERE d.company_id = CAST(:c AS uuid) AND d.sie_dim_no = :n
      """),
      {"c": str(company_id), "n": int(sie_dim_no)},
    )
  ).all()
  return (rows[0].dimension_name if rows else None), {r.code: r.name for r in rows if r.code is not None}
