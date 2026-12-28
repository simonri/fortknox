"""Resultatrapport: the operational P&L report (port of src/lib/reports/resultatrapport.ts).

Every account in classes 3-8 with the window and the year before side by side, for ongoing reconciliation, not for the
årsbokslut. Class 8 is split as the resultaträkning splits it. 8999 is listed like any class-8 account: after an omföring booked
by hand "Beräknat resultat" reads zero, as in huvudboken; the formal resultaträkning leaves it out."""

from calendar import monthrange
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.money import round_ore
from api.reports.budget_vs_actual import comparison
from api.reports.class_8_groups import RESULT_AFTER_FINANCIAL_LABEL, split_class8
from api.reports.latest_vouchers import latest_vouchers_or_none_shown
from api.reports.report_budget import LoadedReportBudget, load_report_budget
from api.reports.result_rows import RESULT_CLASS_LABELS, resultatrapport_rows, signed_amount

_ZERO = Decimal(0)
_VISIBLE = Decimal("0.005")


async def generate_resultatrapport(
  session: AsyncSession,
  company_id: UUID | str,
  fiscal_period_id: UUID | str,
  *,
  from_date: str | None = None,
  to_date: str | None = None,
  dimensions: dict[str, str] | None = None,
  budget_id: str | None = None,
) -> dict[str, Any]:
  """generateResultatrapport: the ResultatrapportReport. With `budget_id` every row carries the Budget and Avvikelse figures, and
  accounts budgeted but not booked are rows too (whole months only, report_budget)."""
  found = (
    await session.execute(
      text("SELECT period_start, period_end, previous_period_id FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"p": str(fiscal_period_id), "c": str(company_id)},
    )
  ).one_or_none()
  if found is None:
    raise LookupError("Fiscal period not found")
  period_start, period_end = found.period_start.isoformat(), found.period_end.isoformat()
  start, end = from_date or period_start, to_date or period_end

  rows = await resultatrapport_rows(session, company_id, fiscal_period_id, from_date=from_date, to_date=to_date, dimensions=dimensions)
  current = {r["account_number"]: signed_amount(r) for r in rows}
  names = {r["account_number"]: (r["account_name"], r["account_class"]) for r in rows}

  # No comparison under a dimension filter: project codes are time-limited, so "this code last year" may be another project.
  prior: dict[str, Decimal] = {}
  prior_period = None
  if not dimensions:
    if from_date or to_date:
      prior_period, prior = await _same_window_last_year(session, company_id, start, end, names)
    else:
      period = {"period_start": period_start, "previous_period_id": found.previous_period_id}
      previous = await resolve_previous_fiscal_period(session, company_id, period)
      if previous:
        prior = _by_account(await resultatrapport_rows(session, company_id, previous["id"]), names)
        prior_period = {"start": previous["period_start"], "end": previous["period_end"]}

  budget = None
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
      dimensions=dimensions,
    )
  applied = budget if budget is not None and budget.info["applied"] else None
  if applied:
    for account in applied.by_account:
      names.setdefault(account, (applied.account_names.get(account, ""), int(account[0])))

  # An unfiltered voucher range beside a filtered result invites the wrong conclusion.
  latest = [] if dimensions else await latest_vouchers_or_none_shown(session, company_id, fiscal_period_id, from_date=start, to_date=end)
  groups = _groups(names, current, prior, applied)
  after_financial = _result_after_financial(groups, applied is not None)
  net = sum(current.values(), _ZERO)
  return {
    "groups": groups,
    **({"result_after_financial": after_financial} if after_financial else {}),
    "net_result_current": round_ore(net),
    "net_result_prior": round_ore(sum(prior.values(), _ZERO)),
    "period": {"start": start, "end": end},
    "prior_period": prior_period,
    **({"latest_vouchers": latest} if latest else {}),
    **({"budget": budget.info} if budget else {}),
    **({"net_result_budget": comparison(sum(applied.by_account.values(), _ZERO), net)} if applied else {}),
  }


def shift_date_one_year_back(iso_date: str) -> str:
  """shiftDateOneYearBack: 2026-03-15 -> 2025-03-15; a leap day clamps to 28 February."""
  year, month, day = (int(part) for part in iso_date.split("-"))
  return f"{year - 1}-{month:02d}-{min(day, monthrange(year - 1, month)[1]):02d}"


async def _same_window_last_year(
  session: AsyncSession, company_id: UUID | str, start: str, end: str, names: dict[str, tuple[str, int]]
) -> tuple[dict[str, str] | None, dict[str, Decimal]]:
  """The window shifted one year back, summed over the räkenskapsår it covers: a brutet år can split it in two, and a long first
  year can hold both windows. A window longer than a year would overlap itself, so it gets no comparison."""
  shifted_from, shifted_to = shift_date_one_year_back(start), shift_date_one_year_back(end)
  if shifted_to >= start:
    return None, {}
  periods = (
    await session.execute(
      text("""
        SELECT id, period_start::text AS period_start, period_end::text AS period_end FROM fiscal_periods
        WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(CAST(:to AS text) AS date) AND period_end >= CAST(CAST(:from AS text) AS date)
        ORDER BY period_start
      """),
      {"c": str(company_id), "from": shifted_from, "to": shifted_to},
    )
  ).all()
  if not periods:
    return None, {}
  prior: dict[str, Decimal] = {}
  for period in periods:
    window = {"from_date": max(shifted_from, period.period_start), "to_date": min(shifted_to, period.period_end)}
    for account, amount in _by_account(await resultatrapport_rows(session, company_id, period.id, **window), names).items():
      prior[account] = round_ore(prior[account] + amount) if account in prior else amount
  return {"start": shifted_from, "end": shifted_to}, prior


def _by_account(rows: Sequence[Mapping[str, Any]], names: dict[str, tuple[str, int]]) -> dict[str, Decimal]:
  """Each account's amount; an account the current window lacks gets its name from here."""
  for r in rows:
    names.setdefault(r["account_number"], (r["account_name"], r["account_class"]))
  return {r["account_number"]: signed_amount(r) for r in rows}


def _groups(
  names: Mapping[str, tuple[str, int]], current: Mapping[str, Decimal], prior: Mapping[str, Decimal], budget: LoadedReportBudget | None
) -> list[dict[str, Any]]:
  groups = []
  for klass, label in RESULT_CLASS_LABELS.items():
    shown = []
    for account in sorted(account for account, (_, of) in names.items() if of == klass):
      amounts = (current.get(account, _ZERO), prior.get(account, _ZERO), budget.by_account.get(account, _ZERO) if budget else _ZERO)
      if any(abs(amount) >= _VISIBLE for amount in amounts):
        shown.append((account, *amounts))
    if not shown:
      continue
    rows = [
      {
        "account_number": account,
        "account_name": names[account][0],
        "current_period": round_ore(now),
        "prior_period": round_ore(then),
        **({"budget": comparison(planned, now)} if budget else {}),
      }
      for account, now, then, planned in shown
    ]
    now_sum, then_sum, planned_sum = (sum((row[i] for row in shown), _ZERO) for i in (1, 2, 3))
    groups.append(
      {
        "class": klass,
        "class_label": label,
        "rows": rows,
        "subtotal_current": round_ore(now_sum),
        "subtotal_prior": round_ore(then_sum),
        **({"subtotal_budget": comparison(planned_sum, now_sum)} if budget else {}),
        **({"subgroups": _class8_subgroups(rows, budget is not None)} if klass == 8 else {}),
      }
    )
  return groups


def _class8_subgroups(rows: Sequence[dict[str, Any]], with_budget: bool) -> list[dict[str, Any]]:
  subgroups = []
  for group, members in split_class8(rows, lambda row: row["account_number"]):
    current = sum((row["current_period"] for row in members), _ZERO)
    subgroups.append(
      {
        "key": group.key,
        "label": group.heading,
        "total_label": group.total_label,
        "above_result_after_financial": group.above_result_after_financial,
        "rows": members,
        "subtotal_current": round_ore(current),
        "subtotal_prior": round_ore(sum((row["prior_period"] for row in members), _ZERO)),
        **({"subtotal_budget": comparison(sum((row["budget"]["budget"] for row in members), _ZERO), current)} if with_budget else {}),
      }
    )
  return subgroups


def _result_after_financial(groups: Sequence[Mapping[str, Any]], with_budget: bool) -> dict[str, Any] | None:
  """Classes 3-7 and the class-8 blocks above the line; None when class 8 has none, as the resultaträkning prints no such line."""
  above = [sub for group in groups if group["class"] == 8 for sub in group["subgroups"] if sub["above_result_after_financial"]]
  if not above:
    return None
  parts = [*(group for group in groups if group["class"] < 8), *above]
  current = sum((part["subtotal_current"] for part in parts), _ZERO)
  return {
    "label": RESULT_AFTER_FINANCIAL_LABEL,
    "current": round_ore(current),
    "prior": round_ore(sum((part["subtotal_prior"] for part in parts), _ZERO)),
    **({"budget": comparison(sum((part["subtotal_budget"]["budget"] for part in parts), _ZERO), current)} if with_budget else {}),
  }
