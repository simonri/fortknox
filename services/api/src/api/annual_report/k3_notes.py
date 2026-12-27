"""The K3 notes of an årsredovisning (src/lib/bokslut/arsredovisning/build-data.ts buildK3Noter, BFNAR 2012:1).

Väsentliga händelser efter balansdagen (ÅRL 5 kap. 22 §, K3 32.4) is not here: the user answers it and the disclosure matrix
prints it, never a default "Inga"."""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.anlaggningstillgangar_note import CATEGORY_LABELS, build_anlaggningstillgangar_note, compute_rollforward_totals, holds_write_downs
from api.annual_report.in_year_opening import in_year_opening_warnings
from api.annual_report.ixbrl.document.statements import k2_asset_post_label, k3_asset_post_label
from api.annual_report.ixbrl.k2_mapper import k2_legal_form_of
from api.annual_report.k3_noter_builder import (
  DeferredTaxInBooks,
  DeferredTaxSides,
  any_asset_has_components,
  build_k3_redovisningsprinciper,
  build_materiella_anlaggningar_note,
  build_uppskjuten_skatt_note,
)
from api.annual_report.k3_presentation import K3_SPLITS, k3_br_post_for_account
from api.annual_report.ledger_fixed_asset_notes import build_financial_fixed_assets_note, build_tangible_impairment_note, tangible_impairment_balance
from api.annual_report.register_disclosures import effective_disclosure_texts
from api.annual_report.report_notes import (
  NoteInputs,
  Notes,
  add_long_term_debt_note,
  add_medelantal_note,
  add_parent_company_note,
  build_rollforward_assets,
  check_rollforward_ties_out,
  share_capital_of,
  share_capital_text,
)
from api.annual_report.trial_balance import TrialBalanceRow, net
from api.closing.asset_write_downs import register_write_downs_by_account
from api.closing.deferred_tax import DeferredTaxMovement
from api.money import js_math_round, round_ore, to_double
from api.reports.income_definitions import AccountRange
from api.reports.sign_reclassification import is_in_ranges

_ZERO = Decimal(0)
_HALF_ORE = Decimal("0.005")
_DEFERRED_TAX_EXPENSE = (AccountRange("8940", "8949"),)
_POST_RANGES = {split.concept: split.ranges for split in K3_SPLITS}
DEFERRED_TAX_FAILED_WARNING = "Uppskjutna skatter-noten kunde inte beräknas automatiskt. Kontrollera kontona 2240, 1370 och 8940 och kör om bokslutet."
_LEASED = re.compile("leas", re.IGNORECASE)


@dataclass(frozen=True)
class _DeferredTaxInBooks:
  """The year's deferred tax, on the BAS ranges of the K3 balance sheet's own posts."""

  # Uppskjuten skatteskuld (2240-2249), credit-positive.
  liability: DeferredTaxMovement
  # Uppskjuten skattefordran (1370-1379), debit-positive.
  asset: DeferredTaxMovement
  # The year's uppskjuten skatt in the resultaträkning (8940-8949), a cost positive.
  expense: Decimal

  @property
  def sides(self) -> DeferredTaxSides:
    """Which posts the balansräkning carries at the start or the end of the year: none when only 8940 moved."""
    return DeferredTaxSides(*(post.opening != 0 or post.closing != 0 for post in (self.liability, self.asset)))


def _deferred_tax_in_books(rows: Sequence[TrialBalanceRow]) -> _DeferredTaxInBooks | None:
  """The movement of the deferred tax posts, each change its own closing less its opening so the note ties to the balansräkning
  whichever side the year's deferred tax moved. None without any such activity, the normal case: a balance appears when the K3
  deferred tax was posted, or from legacy postings and imported history. The redovisningsprinciper and the "Uppskjutna
  skatter" note are both driven by this one result, so they cannot disagree."""

  def total(ranges: Sequence[AccountRange], side: str) -> Decimal:
    return round_ore(sum((net(row, side) for row in rows if is_in_ranges(row["account_number"], ranges)), _ZERO))

  def movement(concept: str, sign: int) -> DeferredTaxMovement:
    # Added to zero, so a side without a balance never prints as minus zero.
    opening, closing = (_ZERO + sign * total(_POST_RANGES[concept], side) for side in ("opening", "closing"))
    return DeferredTaxMovement(opening, closing - opening, closing)

  held = _DeferredTaxInBooks(movement("UppskjutenSkatteskuld", -1), movement("UppskjutenSkattefordran", 1), total(_DEFERRED_TAX_EXPENSE, "period"))
  return held if any(held.sides) or held.expense != 0 else None


def _has_capitalized_lease_asset(rows: Iterable[TrialBalanceRow]) -> bool:
  """The balansräkning carries an anläggningstillgång the company's OWN chart of accounts names as leased: an account of
  kontogrupp 12 (where BAS keeps capitalised leases) whose name contains "leas". Numbers cannot tell an owned 1220 inventarie
  from a leased one, and names travel with a balance from an SIE import. 1720 Förutbetalda leasingavgifter is the operational
  treatment and stays out. The net balance counts: a lease disposed of in the year has both sides non-zero and nothing left."""
  return any(
    "1200" <= row["account_number"] < "1300" and _LEASED.search(row.get("account_name") or "") and abs(net(row, "closing")) > _HALF_ORE for row in rows
  )


def _months_between(start: str, end: str) -> int:
  """Whole months from `start` to `end`."""
  first, last = date.fromisoformat(start), date.fromisoformat(end)
  return (last.year - first.year) * 12 + last.month - first.month - (last.day < first.day)


def _number(value: Any) -> Decimal:
  """JS `Number(value) || 0` of a value from jsonb."""
  try:
    number = Decimal(str(value or 0))
  except InvalidOperation:
    return _ZERO
  return _ZERO if number.is_nan() else number


def _with_component_figures(asset: Mapping[str, Any], period_end: str) -> dict[str, Any]:
  """The asset with its stored components ({name, cost, useful_life_months, salvage_value}) as the note prints them, each
  written off linearly up to the end of the year."""
  stored = asset.get("k3_components")
  if not isinstance(stored, list):
    return {**asset, "k3_components": None}

  def figures(component: Mapping[str, Any]) -> dict[str, Any]:
    cost, salvage, life = (_number(component.get(key)) for key in ("cost", "salvage_value", "useful_life_months"))
    elapsed = max(_ZERO, min(life, Decimal(_months_between(asset["acquisition_date"], period_end))))
    return {
      "name": component.get("name"),
      "acquisition_cost": cost,
      "accumulated_depreciation": js_math_round(to_double((cost - salvage) * elapsed / life)) if life > 0 else 0,
      "useful_life_months": life,
    }

  return {**asset, "k3_components": [figures(component) for component in stored]}


async def _add_fixed_asset_notes(notes: Notes, session: AsyncSession, company_id: UUID, inputs: NoteInputs) -> bool:
  """The roll-forward per register category (ÅRL 5:8 §): K3 kap. 17 layers component depreciation on top, but this is the
  statutory baseline. One source per nedskrivning (ÅRL 5 kap. 8 § p. 5): the register's in the roll-forward, the rest of the
  ledger's write-down accounts in the note after it, then the finansiella anläggningstillgångar the register never reaches.
  Whether the roll-forward was printed."""
  legal_form = k2_legal_form_of(inputs.company.entity_type)
  start, end, rows = inputs.period.period_start, inputs.period.period_end, inputs.tb_full_rows
  assets, in_year_openings = await build_rollforward_assets(session, company_id, inputs, lambda account: k3_br_post_for_account(account, legal_form))
  registered = register_write_downs_by_account(inputs.assets, start, end)
  rollforward = build_anlaggningstillgangar_note(note_number=notes.next_number, assets=assets, period_start=start, period_end=end)
  if rollforward:
    notes.add_note(rollforward)
    check_rollforward_ties_out(
      notes,
      carrying=compute_rollforward_totals(assets, start, end).ub_redovisat,
      tb_full_rows=rows,
      blocking=holds_write_downs(assets),
      impairments=tangible_impairment_balance(rows, registered),
    )
    # The note ties only its total and prints per category: a post whose in-year opening amounts may not stand as the books hold
    # them is named.
    notes.warnings += in_year_opening_warnings(
      in_year_openings,
      lambda post: k3_asset_post_label(post) or k2_asset_post_label(post) or post,
      lambda category: CATEGORY_LABELS.get(category, category),
    )
  notes.add_note(build_tangible_impairment_note(rows, notes.next_number, registered))
  notes.add_note(build_financial_fixed_assets_note(rows, notes.next_number))
  return rollforward is not None


async def build_k3_notes(session: AsyncSession, company_id: UUID, inputs: NoteInputs) -> tuple[Notes, bool]:
  """The notes, and whether the ÅRL 5:8 roll-forward was printed from the register."""
  notes = Notes()
  assets = [_with_component_figures(asset, inputs.period.period_end) for asset in inputs.assets]
  deferred_tax: _DeferredTaxInBooks | None = None
  in_books: DeferredTaxInBooks
  try:
    deferred_tax = _deferred_tax_in_books(inputs.tb_full_rows)
    in_books = "recognized" if deferred_tax else "none"
  except Exception:
    # A failed read may not print an affirmative denial.
    in_books = "unknown"
    notes.warnings.append(DEFERRED_TAX_FAILED_WARNING)
  notes.add_note(
    build_k3_redovisningsprinciper(
      has_components=any_asset_has_components(assets),
      deferred_tax=in_books,
      deferred_tax_sides=deferred_tax.sides if deferred_tax else None,
      has_capitalized_lease=_has_capitalized_lease_asset(inputs.tb_full_rows),
      holds_land=any(not asset["disposed_at"] and asset["category"] == "land" for asset in assets),
    )
  )

  if inputs.company.entity_type in ("aktiebolag", "unknown") and (share_capital := share_capital_of(inputs.company)):
    notes.add("Aktiekapital", share_capital_text(share_capital))
  elif inputs.company.entity_type == "aktiebolag":
    notes.warnings.append(
      "Aktiekapitalnoten utelämnas eftersom uppgifter om aktiekapital saknas i Inställningar → Företaget → Företagsuppgifter. För ett mindre företag "
      + "är noten frivillig; ett större företag ska ange antal aktier och kvotvärde (ÅRL 5 kap. 34 §)."
    )

  notes.add_note(build_materiella_anlaggningar_note(note_number=notes.next_number, assets=assets))
  from_register = await _add_fixed_asset_notes(notes, session, company_id, inputs)
  if deferred_tax:
    notes.add_note(
      build_uppskjuten_skatt_note(
        note_number=notes.next_number,
        liability=deferred_tax.liability if deferred_tax.sides.liability else None,
        asset=deferred_tax.asset if deferred_tax.sides.asset else None,
        expense=deferred_tax.expense,
      )
    )
  add_medelantal_note(notes, inputs)
  add_long_term_debt_note(notes, inputs.narrative)
  # The registers in Avtal och åtaganden write these; the manual text overrides (register_disclosures.py).
  disclosed = effective_disclosure_texts(inputs.narrative, inputs.register_texts)
  notes.add("Eventualförpliktelser", disclosed["contingent_liabilities"] or "Inga.")
  notes.add("Ställda säkerheter", disclosed["securities_pledged"] or "Inga.")
  add_parent_company_note(notes, disclosed)
  return notes, from_register
