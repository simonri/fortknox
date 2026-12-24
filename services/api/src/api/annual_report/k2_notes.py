"""The K2 notes of an årsredovisning (src/lib/bokslut/arsredovisning/build-data.ts buildK2Noter)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.anlaggningstillgangar_note import DepreciationPrinciplePosts, depreciation_principle_lines, depreciation_principles, holds_write_downs
from api.annual_report.disclosures.evaluation import DISCLOSURE_REQUIREMENTS, normalize_disclosure_answers
from api.annual_report.equity_specification import load_equity_entries
from api.annual_report.ixbrl.document.statements import k2_asset_post_label
from api.annual_report.ixbrl.k2_mapper import K2_BR_MAPPINGS, ConceptAmounts, k2_br_post_for_account, k2_legal_form_of
from api.annual_report.k2_fixed_asset_note import (
  align_carrying_with_balance_sheet,
  build_k2_fixed_asset_tables,
  carried_from_earlier_years,
  fixed_asset_note_body,
  fixed_asset_note_carrying_total,
  fixed_asset_post_tie_out,
  normalize_fixed_asset_note_rows,
  stated_translation_issues,
  stated_write_down_issues,
  unstated_write_down_releases,
)
from api.annual_report.ledger_fixed_asset_notes import (
  build_tangible_impairment_note,
  gross_movements_by_post,
  tangible_impairment_balance,
  without_internal_movements,
  write_downs_outside_register_by_post,
)
from api.annual_report.narrative_service import list_fixed_asset_note_rows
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
from api.common.zod import js_trim
from api.companies.entity_type import is_entity_type, prepares_arsredovisning
from api.money import round_ore

_ZERO = Decimal(0)
_MANAGEMENT_LOANS = next(requirement for requirement in DISCLOSURE_REQUIREMENTS if requirement.id == "not.lan_ledande")


def _label_of_post(post: str) -> str:
  return k2_asset_post_label(post) or post


def _add_principles_note(notes: Notes, inputs: NoteInputs, framework_switch_reason: str | None) -> None:
  """The framework is named only for a form that prepares an årsredovisning: the note never asserts one the company is not on.
  A switch of K-regelverk is a change of accounting principle, and a company that left K3 for K2 states its reasons in a note
  (BFNAR 2012:4 punkt 3): here, the note the iXBRL document tags as RedovisningsVarderingsprinciper."""
  entity_type = inputs.company.entity_type
  principles = (
    "Årsredovisningen är upprättad i enlighet med Årsredovisningslagen och Bokföringsnämndens allmänna råd BFNAR 2016:10 Årsredovisning i mindre företag (K2)."
    if is_entity_type(entity_type) and prepares_arsredovisning(entity_type)
    else "Årsredovisningen är upprättad i enlighet med Årsredovisningslagen och Bokföringsnämndens allmänna råd."
  )
  if reason := js_trim(framework_switch_reason or ""):
    principles += (
      "\n\nByte av regelverk: Från och med detta räkenskapsår tillämpar företaget BFNAR 2016:10 (K2) i stället för BFNAR 2012:1 (K3). Skälen för bytet: "
      + f"{reason}"
    )
  notes.add("Redovisnings- och värderingsprinciper", principles)


def _add_share_capital_note(notes: Notes, inputs: NoteInputs) -> None:
  """An unknown form may be an aktiebolag nobody has configured yet, so it is warned too: silence would let an incomplete
  document through. A missing figure is never written in the note, which is filed."""
  if inputs.company.entity_type not in ("aktiebolag", "unknown"):
    return
  if share_capital := share_capital_of(inputs.company):
    notes.add("Aktiekapital", share_capital_text(share_capital))
  else:
    notes.warnings.append(
      "Aktiekapitalnoten saknas eftersom uppgifter om aktiekapital inte finns i Inställningar → Företaget → Företagsuppgifter. K2 / ÅRL kräver att "
      + "noten innehåller registrerat belopp innan inlämning till Bolagsverket."
    )


def _add_depreciation_note(notes: Notes, inputs: NoteInputs) -> None:
  """Avskrivningstider from the register as it stood on the balance sheet date, one row per balance sheet post so the iXBRL
  document can tag it: an asset bought after that date is not in this year's report, and one sold after it still was."""
  legal_form, period_end = k2_legal_form_of(inputs.company.entity_type), inputs.period.period_end
  held_at_year_end = [
    {**asset, "disposed_at": None} if asset["disposed_at"] and asset["disposed_at"] > period_end else asset
    for asset in inputs.assets
    if asset["acquisition_date"] <= period_end
  ]
  principles = depreciation_principles(
    held_at_year_end,
    DepreciationPrinciplePosts(post_of_account=lambda account: k2_br_post_for_account(account, legal_form), label_of_post=_label_of_post),
  )
  if lines := depreciation_principle_lines(principles):
    notes.add("Avskrivningar", "\n".join(lines))
    if principles.rows:
      notes.entries[-1]["depreciationPrinciples"] = principles.rows


async def _add_fixed_asset_notes(notes: Notes, session: AsyncSession, company_id: UUID, inputs: NoteInputs, balance_sheet: ConceptAmounts) -> None:
  """The anläggningstillgångar roll-forward (ÅRL 5:8 §), one table per balance sheet post, every figure from one source
  (k2_fixed_asset_note.py): the register, what the post's write-down accounts hold beyond it, and the few rows neither can
  tell apart as the user stated them. Then the note on the nedskrivningar no table shows."""
  legal_form = k2_legal_form_of(inputs.company.entity_type)
  period, rows = inputs.period, inputs.tb_full_rows

  def post_of_account(account: str) -> str | None:
    return k2_br_post_for_account(account, legal_form)

  # A post whose in-year opening amounts could not be placed is reported by the per-post tie-out below.
  rollforward_assets = (await build_rollforward_assets(session, company_id, inputs, post_of_account)).assets
  stated = normalize_fixed_asset_note_rows(inputs.narrative.get("fixed_asset_note_rows"))
  # An omräkningsdifferens stated in an earlier year is still on the post's accounts: the year opens with what the years
  # before it stated.
  earlier = [year for year in inputs.periods if year.period_end < period.period_start]
  stated_by_period = await list_fixed_asset_note_rows(session, company_id) if earlier else {}
  carried = carried_from_earlier_years([stated_by_period[year.id] for year in earlier if year.id in stated_by_period])
  registered = register_write_downs_by_account(inputs.assets, period.period_start, period.period_end)
  outside = write_downs_outside_register_by_post(rows, registered, post_of_account)
  # Accounts both credited and debited beyond the register may hold a movement between two accounts of the post, or a
  # verifikat with its storno: neither is a nedskrivning or an återföring. The year's verifikat say which.
  if both_ways := [account for held in outside.values() if held.has_both_movements() for account in held.accounts]:
    vouchers = await load_equity_entries(
      session, company_id, {"id": period.id, "name": "", "period_start": period.period_start, "period_end": period.period_end}, None, both_ways
    )
    outside = without_internal_movements(outside, vouchers)
  tables = build_k2_fixed_asset_tables(
    assets=rollforward_assets,
    period_start=period.period_start,
    period_end=period.period_end,
    stated=stated,
    post_of_account=post_of_account,
    label_of_post=_label_of_post,
    post_order=[mapping.concept for mapping in K2_BR_MAPPINGS],
    outside_write_downs=outside,
    carried=carried,
  )
  # A stated nedskrivning row must be booked on the post's write-down accounts.
  notes.errors += stated_write_down_issues(stated, outside, _label_of_post)
  # One source per nedskrivning: a post with a table shows all of its own there; the write-down accounts of the other posts
  # go in the ledger note, as under K3.
  in_tables = {account for table in tables if table["post"] in outside for account in outside[table["post"]].accounts}
  ledger_note_rows = [row for row in rows if row["account_number"] not in in_tables]
  if tables:
    rows_by_post: dict[str | None, list[TrialBalanceRow]] = {}
    for row in rows:
      rows_by_post.setdefault(post_of_account(row["account_number"]), []).append(row)

    def on_books(post: str, at: Literal["opening", "closing"]) -> Decimal:
      return sum((net(row, at) for row in rows_by_post.get(post, [])), _ZERO)

    def booked(post: str, at: Literal["opening", "closing"]) -> Decimal:
      """Less what the ledger note discloses for the post, when its write-downs beyond the register could not go in the
      table."""
      in_ledger_note = [row for row in rows_by_post.get(post, []) if row["account_number"] not in in_tables]
      return round_ore(on_books(post, at) - tangible_impairment_balance(in_ledger_note, registered, at))

    # Each post against the books of its own balance sheet post, at the end of the year and at its start, then the note as a
    # whole. One message per cause: the whole is not reported on top of a post with stated rows that closes wrong, and a post
    # the register alone fills is named for its closing only when the whole ties. An opening balance the books did not hold is
    # a finding of its own.
    per_post = fixed_asset_post_tie_out(
      tables, {*stated, *carried}, booked_opening=lambda post: booked(post, "opening"), booked_closing=lambda post: booked(post, "closing")
    )
    notes.errors += per_post.errors
    # A stated omräkningsdifferens must be booked on the post's anskaffnings- or avskrivningskonton. The tie of the post's value
    # cannot see two rows that cancel, so the posts that tie are checked block by block.
    notes.errors += stated_translation_issues(
      [table for table in tables if table["post"] is None or table["post"] not in per_post.untied_posts],
      stated,
      gross_movements_by_post(
        rows,
        post_of_account,
        # Mark is never depreciated: the account its row names holds no avskrivningar.
        accumulated_accounts={asset["bas_accumulated_account"] for asset in inputs.assets if asset["useful_life_months"] > 0},
        write_down_accounts=set(registered),
      ),
    )
    if not per_post.closing_blocked and check_rollforward_ties_out(
      notes,
      carrying=fixed_asset_note_carrying_total(tables),
      tb_full_rows=rows,
      blocking=holds_write_downs(rollforward_assets),
      impairments=tangible_impairment_balance(ledger_note_rows, registered),
    ):
      notes.warnings += per_post.closing_warnings
    notes.warnings += per_post.opening_warnings
    # A debit on the write-down accounts beyond the register prints as an återföring unless a stated row says it left with an
    # asset: say so.
    notes.warnings += unstated_write_down_releases(tables, stated, outside)

    def printed(post: str) -> Decimal | None:
      return amount.current if (amount := balance_sheet.get(post)) else None

    # A table that ties to its post's accounts prints the balance sheet's own figure for the post, so the note and the balance
    # sheet show one number.
    aligned = align_carrying_with_balance_sheet(tables, lambda post: round_ore(on_books(post, "closing")) if post in rows_by_post else None, printed)
    notes.add("Anläggningstillgångar", fixed_asset_note_body(aligned))
    notes.entries[-1]["fixedAssets"] = aligned
  notes.add_note(build_tangible_impairment_note(ledger_note_rows, notes.next_number, registered))


def _add_management_loans_note(notes: Notes, narrative: Mapping[str, Any]) -> None:
  """Lån till ledande befattningshavare (ÅRL 5 kap. 18 §), which 5 kap. 1 § puts on a mindre företag too, from the answer the
  K3 disclosure matrix stores. Not stated, or stated not to apply: no note. A year that says it applies but states no text
  cannot be filed without the note, so that is an error."""
  answer = normalize_disclosure_answers(narrative.get("disclosure_answers")).get(_MANAGEMENT_LOANS.id, {})
  if answer.get("applies") is not True:
    return
  if body := js_trim(answer.get("text") or ""):
    notes.add(_MANAGEMENT_LOANS.title, body)
  else:
    notes.errors.append(f"{_MANAGEMENT_LOANS.title}: noten saknar text. {_MANAGEMENT_LOANS.text_label} (ÅRL 5 kap. 18 §)")


async def build_k2_notes(
  session: AsyncSession, company_id: UUID, inputs: NoteInputs, *, balance_sheet: ConceptAmounts, framework_switch_reason: str | None
) -> Notes:
  """`balance_sheet`: the posts as the document prints them, which the notes repeat. `framework_switch_reason`: why the year
  switched from K3 to K2 (BFNAR 2012:4 punkt 3)."""
  notes = Notes()
  _add_principles_note(notes, inputs, framework_switch_reason)
  _add_share_capital_note(notes, inputs)
  _add_depreciation_note(notes, inputs)
  await _add_fixed_asset_notes(notes, session, company_id, inputs, balance_sheet)
  add_medelantal_note(notes, inputs)
  add_long_term_debt_note(notes, inputs.narrative)
  # The registers in Avtal och åtaganden write these; the manual text overrides (register_disclosures.py).
  disclosed = effective_disclosure_texts(inputs.narrative, inputs.register_texts)
  notes.add("Ställda säkerheter", disclosed["securities_pledged"] or "Inga.")
  notes.add("Eventualförpliktelser", disclosed["contingent_liabilities"] or "Inga.")
  _add_management_loans_note(notes, inputs.narrative)
  add_parent_company_note(notes, disclosed)
  return notes
