"""Balansrapport: the operational balance report (port of src/lib/reports/balansrapport.ts).

Every account of classes 1-2 with the year's ingående balans, the ingående saldo where the range starts, the change and UB,
under the balance-sheet headings of the årsredovisning (ÅRL bilaga 1, K2). The K2 mapper places the accounts, so this report
and the årsredovisning cannot place one differently; the statutory sign reclassifications belong to the årsredovisning, not to
a per-account report.

Every row is debit-positive: class 1 renders positive, class 2 negative, and
total_assets_ub + total_equity_liabilities_ub = beraknat_resultat + differens.
"""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.ixbrl.k2_mapper import K2_BR_LAYOUT, K2BrHeading, K2BrSection, k2_br_section_for_account, k2_legal_form_for
from api.companies.entity_type import prepares_arsredovisning, resolve_company_entity_type
from api.money import round_ore, sum_ore
from api.reports.balance_sheet import computed_result
from api.reports.imbalance_diagnosis import build_imbalance_diagnosis
from api.reports.latest_vouchers import latest_vouchers_or_none_shown
from api.reports.trial_balance import generate_trial_balance_with_year_opening

_ZERO = Decimal(0)

CLASS_LABELS = {1: "1 Tillgångar", 2: "2 Eget kapital, obeskattade reserver, avsättningar och skulder"}

# Accounts no balance-sheet post covers: a BAS group header such as 1200, or another legal form's equity account (2010 in an
# aktiebolag). Listed apart, as the årsredovisning reports them missing, never folded into a neighbouring heading.
UNCLASSIFIED = {
  "key": "unclassified",
  "label": "Ej klassificerade konton",
  "note": ("Kontona kan inte placeras under någon rubrik, oftast för att de inte finns i BAS-kontoplanen. Flytta saldot till ett BAS-konto under rätt rubrik."),
}

# BAS kontogrupp 20. A form that prepares no årsredovisning (enskild firma) has no bundet/fritt split: one heading.
_EQUITY_ACCOUNT_GROUP = "20"


async def generate_balansrapport(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, *, from_date: str | None = None, to_date: str | None = None
) -> dict[str, Any]:
  """generateBalansrapport: the BalansrapportReport."""
  period = (
    await session.execute(
      text("SELECT period_start, period_end FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"p": str(fiscal_period_id), "c": str(company_id)},
    )
  ).one_or_none()
  if period is None:
    raise LookupError("Fiscal period not found")
  start, end = from_date or period.period_start.isoformat(), to_date or period.period_end.isoformat()

  entity_type = await resolve_company_entity_type(session, company_id)
  # Classes 1-2 only, and 2099 must carry årets resultat.
  balance = await generate_trial_balance_with_year_opening(session, company_id, fiscal_period_id, closing_entry="include", from_date=from_date, to_date=to_date)
  # The report accumulates from the year's start, so the vouchers have no lower bound even when from_date narrows it.
  latest = await latest_vouchers_or_none_shown(session, company_id, fiscal_period_id, to_date=end)

  split_equity = prepares_arsredovisning(entity_type)
  legal_form = k2_legal_form_for(entity_type)

  def section_of(account_number: str) -> str | None:
    if not split_equity and account_number.startswith(_EQUITY_ACCOUNT_GROUP):
      return "egetKapital"
    return k2_br_section_for_account(account_number, legal_form)

  groups = []
  for klass in (1, 2):
    rows = []
    for r in balance["rows"]:
      if r["account_class"] != klass:
        continue
      year_opening = balance["yearOpening"].get(r["account_number"])
      year_ib = round_ore(year_opening["debit"] - year_opening["credit"]) if year_opening else _ZERO
      ib = round_ore(r["opening_debit"] - r["opening_credit"])
      ub = round_ore(r["closing_debit"] - r["closing_credit"])
      # An account emptied before the range still shows: its year IB is not 0.
      if year_ib == ib == ub == 0:
        continue
      rows.append(
        {
          "account_number": r["account_number"],
          "account_name": r["account_name"],
          "year_ib": year_ib,
          "ib": ib,
          "ub": ub,
          "period_change": round_ore(ub - ib),
        }
      )
    if rows:
      sections = _build_sections(rows, K2_BR_LAYOUT.assets if klass == 1 else _equity_liability_layout(split_equity), section_of)
      groups.append({"class": klass, "class_label": CLASS_LABELS[klass], "sections": sections, **_subtotals([_parts_of(s) for s in sections])})

  assets_ub, equity_liabilities_ub = (next((g["subtotal_ub"] for g in groups if g["class"] == klass), _ZERO) for klass in (1, 2))
  # The running year's result from the result accounts; what is left is the differens, never shown as result.
  result = computed_result(balance["rows"])
  diagnosis = None if balance["isBalanced"] else build_imbalance_diagnosis(round_ore(balance["totalDebit"] - balance["totalCredit"]))
  return {
    "groups": groups,
    "total_assets_ub": assets_ub,
    "total_equity_liabilities_ub": equity_liabilities_ub,
    "beraknat_resultat": result,
    "differens": round_ore(assets_ub + equity_liabilities_ub - result),
    "is_balanced": balance["isBalanced"],
    "period": {"start": start, "end": end},
    **({"imbalance_diagnosis": diagnosis} if diagnosis else {}),
    **({"latest_vouchers": latest} if latest else {}),
  }


def _equity_liability_layout(split_equity: bool) -> Sequence[K2BrSection | K2BrHeading]:
  layout = K2_BR_LAYOUT.equity_liabilities
  if split_equity:
    return layout
  return [K2BrSection(node.key, node.label, ()) if node.key == "egetKapital" else node for node in layout]


def _build_sections(
  rows: Sequence[dict[str, Any]], layout: Sequence[K2BrSection | K2BrHeading], section_of: Callable[[str], str | None]
) -> list[dict[str, Any]]:
  """Every row under its heading in layout order, empty headings dropped. A row whose heading is not in this class's layout is
  unclassified, so the sections always add up to the class."""
  leaf_keys = {leaf.key for node in layout for leaf in (node.sections if isinstance(node, K2BrHeading) else (node,))}
  rows_by_key: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    key = section_of(row["account_number"])
    rows_by_key.setdefault(key if key is not None and key in leaf_keys else UNCLASSIFIED["key"], []).append(row)

  sections = []
  for node in layout:
    if isinstance(node, K2BrHeading):
      children = [_section(leaf.key, leaf.label, rows_by_key[leaf.key], []) for leaf in node.sections if leaf.key in rows_by_key]
      if children:
        sections.append(_section(node.key, node.label, [], children))
    elif node.key in rows_by_key:
      sections.append(_section(node.key, node.label, rows_by_key[node.key], []))
  if UNCLASSIFIED["key"] in rows_by_key:
    sections.append(_section(UNCLASSIFIED["key"], UNCLASSIFIED["label"], rows_by_key[UNCLASSIFIED["key"]], [], note=UNCLASSIFIED["note"]))
  return sections


def _section(key: str, label: str, rows: list[dict[str, Any]], children: list[dict[str, Any]], note: str | None = None) -> dict[str, Any]:
  return {
    "key": key,
    "label": label,
    "total_label": f"Summa {label[0].lower()}{label[1:]}",
    **({"note": note} if note else {}),
    "rows": rows,
    "sections": children,
    **_subtotals([(r["year_ib"], r["ib"], r["ub"]) for r in rows] or [_parts_of(c) for c in children]),
  }


def _parts_of(section: Mapping[str, Any]) -> tuple[Decimal, Decimal, Decimal]:
  return section["subtotal_year_ib"], section["subtotal_ib"], section["subtotal_ub"]


def _subtotals(parts: Sequence[tuple[Decimal, Decimal, Decimal]]) -> dict[str, Decimal]:
  year_ib, ib, ub = (sum_ore(list(column)) for column in zip(*parts, strict=True))
  return {"subtotal_year_ib": year_ib, "subtotal_ib": ib, "subtotal_change": round_ore(ub - ib), "subtotal_ub": ub}
