"""Importing a budget file into one budget (accounted#134, part 2): a SIE file's #PBUDGET rows (the Fortnox migration's /sie/4
carries them) or an Excel or CSV sheet, long or wide (port of src/lib/import/budget/import-budget.ts; api.sie.budget_file reads
the file, api.reports.budget_endpoints holds the two doors).

Separate from the ledger import on purpose: a budget is planning data, not räkenskapsinformation, so it needs none of the
import job's machinery (period holds, voucher numbering, undo). The whole file is one call of the atomic grid save
(upsert_budget_lines), so it lands completely or not at all, and the dry run is the same call's preview: the preview the user
confirms is the save's own answer.

What the file's rows become (plan_budget_import, pure):
  - accounts go through the SIE account mapper (api.sie.account_mapper) against the company's kontoplan, with the company's
    stored SIE mappings as overrides, so a Fortnox number the ledger import moved moves here too; an account the kontoplan does
    not have, or a balance account, is skipped and named;
  - a dimension object must exist in the registry, or the row is skipped and the object named (a budget line keeps the journal
    lines' tag contract, and an unknown code would be a tag no report can pick);
  - months outside the budget's year are skipped and counted (a SIE file carries every year's budget; #RAR names them);
  - the sign: SIE is debit positive; a sheet is read in the sign the user confirms, by default the one its class 3 rows
    suggest;
  - rows for the same cell (two source accounts mapped onto one) are added."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select

from api.accounts.bas_data.result_accounts import RESULTATKONTO_FIRST, RESULTATKONTO_LAST, is_resultatkonto, is_revenue_account
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.js_json import js_key_order
from api.models.ledger import Account, Dimension, DimensionValue
from api.models.platform import BudgetLine
from api.money import round_ore
from api.reports.budget_months import fiscal_year_months
from api.reports.budget_schemas import BudgetImportSign
from api.reports.budget_service import BudgetFailure, load_budget, load_period, save_lines
from api.sie.account_mapper import suggest_mappings
from api.sie.budget_file import BudgetFileError, BudgetFileRead, BudgetFileRow, read_sie_budget, read_spreadsheet_budget
from api.sie.file_extensions import has_sie_file_extension
from api.sie.import_lookup import load_mappings
from api.sie.shared.workbook_reader import read_best_sheet_values
from api.sie.sie_encoding import decode_sie, detect_sie_encoding

BUDGET_IMPORT_MAX_BYTES = 10 * 1024 * 1024
"""A budget file is small; 10 MB is a sheet of some 200 000 cells."""
_SPREADSHEET_EXTENSIONS = ("xlsx", "xls", "csv", "ods")
_LIST_CAP = 50
"""Lists in the preview are capped: the counts carry the rest."""
_ZERO = Decimal(0)

type BudgetCell = dict[str, Any]
"""{account_number, month 'YYYY-MM', dimensions, amount}, in the SIE sign; an amount of 0 clears the cell."""
type _CellKey = tuple[str, str, frozenset[tuple[str, str]]]


@dataclass(frozen=True, slots=True)
class BudgetImportPlan:
  lines: list[BudgetCell]
  """For replace, the budget's other cells as 0 too."""
  summary: dict[str, Any]


def _cell_key(account: str, month: str, dimensions: Mapping[str, str]) -> _CellKey:
  return account, month, frozenset(dimensions.items())


def _detect_sign(rows: Sequence[BudgetFileRow]) -> BudgetImportSign | None:
  """The sign the class 3 rows suggest: revenue positive when they add up above zero."""
  revenue = sum((row.amount for row in rows if is_revenue_account(row.account)), _ZERO)
  if revenue == 0:
    return None
  return "revenue_positive" if revenue > 0 else "debit_positive"


def plan_budget_import(
  read: BudgetFileRead,
  *,
  year_months: Sequence[str],
  chart: Sequence[Mapping[str, Any]],
  objects: AbstractSet[tuple[str, str]],
  stored_mappings: Sequence[Mapping[str, Any]] = (),
  sign: BudgetImportSign | None = None,
  replace: bool = False,
  existing: Sequence[Mapping[str, Any]] = (),
) -> BudgetImportPlan:
  """planBudgetImport. `year_months` are the budget year's, 'YYYY-MM'; `chart` the company's kontoplan (every class: a balance
  account is recognised as one); `objects` the registry's (dimension number, code); `existing` the budget's current cells, for
  replace.

  The summary's class totals and result are in the resultatrapport's sign (revenue positive). `sign_suspect`: the amounts read in
  this sign look turned around, revenue (class 3) below zero or costs (classes 4-7) above. A sheet with revenue and costs both
  positive reads that way: the preview says so before anything is saved."""
  detected = None if read.format == "sie" else _detect_sign(read.rows)
  used_sign: BudgetImportSign = "debit_positive" if read.format == "sie" else sign or detected or "debit_positive"
  factor = -1 if used_sign == "revenue_positive" else 1

  # Against this company's kontoplan, not the BAS reference: a budget line needs the account to exist here.
  sources = sorted({row.account for row in read.rows})
  in_chart = {account["account_number"] for account in chart}
  target: dict[str, str] = {}
  not_in_chart: list[str] = []
  balance: list[str] = []
  for mapping in suggest_mappings([{"number": number, "name": read.account_names.get(number, "")} for number in sources], chart, stored_mappings):
    source, mapped = mapping["sourceAccount"], mapping["targetAccount"]
    if not mapped or mapped not in in_chart:
      not_in_chart.append(source)
    elif not is_resultatkonto(mapped):
      balance.append(source)
    else:
      target[source] = mapped

  by_calendar_month = {month[5:7]: month for month in year_months}
  unknown_objects: dict[tuple[str, str], None] = {}
  cells: dict[_CellKey, BudgetCell] = {}
  skipped_rows = outside = 0
  for row in read.rows:
    account = target.get(row.account)
    missing = [(dim_no, row.dimensions[dim_no]) for dim_no in js_key_order(dict(row.dimensions)) if (dim_no, row.dimensions[dim_no]) not in objects]
    if account is None or missing:
      if account is not None:
        unknown_objects.update(dict.fromkeys(missing))
      skipped_rows += 1
      continue
    month = row.month or by_calendar_month.get(row.calendar_month)
    if month is None or month not in year_months:
      outside += 1
      continue
    cell = cells.setdefault(
      _cell_key(account, month, row.dimensions), {"account_number": account, "month": month, "dimensions": row.dimensions, "amount": _ZERO}
    )
    cell["amount"] = round_ore(cell["amount"] + round_ore(row.amount * factor))

  written = [cell for cell in cells.values() if cell["amount"] != 0]
  lines = [*written]
  # Replace clears what the file leaves out, but only when the file gives the year something: a file whose rows were all skipped
  # (another year, unknown accounts) must refuse as empty, never wipe the budget.
  if replace and written:
    kept = {_cell_key(cell["account_number"], cell["month"], cell["dimensions"]) for cell in written}
    lines += [{**cell, "amount": _ZERO} for cell in existing if _cell_key(cell["account_number"], cell["month"], cell["dimensions"]) not in kept]

  by_class: defaultdict[int, Decimal] = defaultdict(Decimal)
  for cell in written:
    by_class[int(cell["account_number"][0])] -= cell["amount"]
  return BudgetImportPlan(
    lines,
    {
      "format": read.format,
      "sign": used_sign,
      "detected_sign": detected,
      "replace": replace,
      "rows_read": len(read.rows),
      "cells": len(written),
      "accounts": len({cell["account_number"] for cell in written}),
      "mapped_accounts": [{"source": source, "target": mapped} for source, mapped in target.items() if source != mapped][:_LIST_CAP],
      "skipped": {
        "accounts_not_in_chart": not_in_chart[:_LIST_CAP],
        "balance_accounts": balance[:_LIST_CAP],
        "unknown_objects": [{"dim_no": dim_no, "code": code} for dim_no, code in unknown_objects][:_LIST_CAP],
        "rows": skipped_rows,
        "months_outside_year": outside,
        "unreadable": read.unreadable[:_LIST_CAP],
        "unreadable_count": len(read.unreadable),
      },
      "file_years": read.years,
      "class_totals": [{"account_class": account_class, "amount": amount} for account_class, amount in sorted(by_class.items())],
      "result": sum(by_class.values(), _ZERO),
      "sign_suspect": by_class.get(3, _ZERO) < 0 or sum(by_class.get(cost, _ZERO) for cost in (4, 5, 6, 7)) > 0,
    },
  )


def _read_budget_file(filename: str, content: bytes) -> BudgetFileRead:
  """The file's rows: a SIE file by its extension, a sheet otherwise."""
  details = {"filename": filename}
  is_sie = has_sie_file_extension(filename)
  if not is_sie and filename.lower().rsplit(".", 1)[-1] not in _SPREADSHEET_EXTENSIONS:
    raise BudgetFailure("BUDGET_IMPORT_UNSUPPORTED_FILE", details)
  try:
    if is_sie:
      return read_sie_budget(decode_sie(content, detect_sie_encoding(content)))
    return read_spreadsheet_budget(read_best_sheet_values(content, filename).rows)
  except BudgetFileError as error:
    raise BudgetFailure(error.code, details) from error
  except Exception as error:
    raise BudgetFailure("BUDGET_IMPORT_UNREADABLE", details) from error


async def _registry_objects(ctx: OperationContext) -> set[tuple[str, str]]:
  query = (
    select(Dimension.sie_dim_no, DimensionValue.code)
    .join(Dimension, Dimension.id == DimensionValue.dimension_id)
    .where(DimensionValue.company_id == ctx.company_id, Dimension.company_id == ctx.company_id)
  )
  return {(str(dim_no), code) for dim_no, code in await ctx.session.execute(query)}


async def _chart(ctx: OperationContext) -> list[dict[str, Any]]:
  query = select(Account.account_number, Account.account_name).where(Account.company_id == ctx.company_id).order_by(Account.account_number)
  return [dict(row) for row in (await ctx.session.execute(query)).mappings()]


async def _current_cells(ctx: OperationContext, budget_id: str) -> list[dict[str, Any]]:
  query = (
    select(BudgetLine.account_number, BudgetLine.month, BudgetLine.dimensions)
    .where(
      BudgetLine.company_id == ctx.company_id,
      BudgetLine.budget_id == UUID(budget_id),
      BudgetLine.account_number.between(RESULTATKONTO_FIRST, RESULTATKONTO_LAST),
    )
    .order_by(BudgetLine.id)
  )
  return [{"account_number": row.account_number, "month": f"{row.month:%Y-%m}", "dimensions": row.dimensions or {}} for row in await ctx.session.execute(query)]


async def import_budget_file(
  ctx: OperationContext, *, budget_id: str, filename: str, content: bytes, sign: BudgetImportSign | None, replace: bool | None, dry_run: bool
) -> OperationOutcome:
  """importBudgetFile: read `content` into the budget. The dry run answers the plan and the save's preview counts as `preview` and
  writes nothing; the real run saves the plan in one call and answers the same as `data`: {budget_id, inserted, updated, deleted,
  unchanged} and the plan's summary."""
  if len(content) > BUDGET_IMPORT_MAX_BYTES:
    return OperationOutcome(ok=False, code="BUDGET_IMPORT_FILE_TOO_LARGE", details={"max_mb": BUDGET_IMPORT_MAX_BYTES // 1024 // 1024})
  if not content:
    return OperationOutcome(ok=False, code="BUDGET_IMPORT_UNREADABLE", details={"filename": filename})
  try:
    budget = await load_budget(ctx, budget_id)
    if budget["archived_at"]:
      raise BudgetFailure("BUDGET_ARCHIVED", {"budget_id": budget_id})
    period = await load_period(ctx, budget["fiscal_period_id"])
    plan = plan_budget_import(
      _read_budget_file(filename, content),
      year_months=fiscal_year_months(period["period_start"], period["period_end"]),
      chart=await _chart(ctx),
      stored_mappings=await load_mappings(ctx.session, ctx.company_id),
      objects=await _registry_objects(ctx),
      sign=sign,
      replace=replace is True,
      existing=await _current_cells(ctx, budget_id) if replace else (),
    )
    if plan.lines:
      counts = await save_lines(ctx, budget_id, plan.lines, [line["dimensions"] for line in plan.lines], dry_run=dry_run)
    elif dry_run:
      # The preview still answers, so the user sees why nothing would be read.
      counts = {"budget_id": budget_id, "inserted": 0, "updated": 0, "deleted": 0, "unchanged": 0}
    else:
      raise BudgetFailure("BUDGET_IMPORT_NOTHING_TO_IMPORT", plan.summary)
  except BudgetFailure as failure:
    return failure.outcome
  result = {**counts, **plan.summary}
  return OperationOutcome(ok=True, dry_run=True, preview=result) if dry_run else OperationOutcome(ok=True, data=result)
