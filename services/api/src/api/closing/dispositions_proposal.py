"""The year's bokslutsdispositioner as proposed (src/lib/bokslut/dispositions-proposal-builder.ts).

The preview reads the ledger once (load_disposition_state) and proposes every disposition with the ones before it pending; the
commit posts them one at a time and re-reads the state before each, through the same per-kind functions, so what is booked is
what was previewed. The state and the proposals keep the TS's keys, because the routes and the MCP tools answer them."""

from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import (
  asset_building_tax,
  bolagsskatt,
  deferred_tax,
  development_fund,
  overavskrivningar,
  repository,
  sarskild_loneskatt,
  settings_repository,
  tax_adjustments,
)
from api.closing.periodiseringsfond import (
  get_periodiseringsfond_cohort_account,
  list_existing_periodiseringsfonder,
  propose_ateforing,
  propose_avsattning,
  resolve_schablonintakt_rate,
)
from api.closing.zeroed_tax import explain_zeroed_tax
from api.common.format import format_currency
from api.common.js_json import js_number
from api.companies.entity_type import EntityType, resolve_company_entity_type, supports_corporate_tax_dispositions, uses_ink2
from api.money import to_double
from api.reports import service as reports
from api.tax.ink2.balances import amount_of
from api.tax.ink2.periodiseringsfond_uppraekning import FondMovement, PeriodiseringsfondUppraekning, compute_periodiseringsfond_uppraekning, has_fond_reversal
from api.tax.ink2.prior_year_deficit import prior_year_deficit, prior_year_deficit_warning


async def load_disposition_state(session: AsyncSession, company_id: UUID, period: Mapping[str, Any], form: EntityType | None = None) -> dict[str, Any]:
  """What every disposition's amount is computed from, read from the ledger, for the period {id, period_start, period_end,
  opening_balance_entry_id}. The GET preview reads it once; the POST re-reads it before each item, because each item it books
  moves the next one's base:

    fiscalPeriodId, fiscalYear, periodStart
    result                the year's result as the declaration reads it, posted dispositions in it (read_year_result)
    taxAdjustments
    bookedTax             bolagsskatt already on 8910 (this flow's and any manual posting)
    existingFonder
    buildingTaxAdjustment INK2S 4.9: book depreciation on fast egendom against its tax plan
    taxYears              the räkenskapsår, read only when fonder were held at the year's start (4.6d)"""
  period_id: str = period["id"]
  result = await bolagsskatt.read_year_result(session, company_id, period_id)
  adjustments = await tax_adjustments.load_tax_adjustment_snapshot(session, company_id, period_id, form)
  booked_tax = await bolagsskatt.get_booked_bolagsskatt(session, company_id, period_id)
  fonder = await list_existing_periodiseringsfonder(session, company_id, period["period_end"], period["period_start"], period["opening_balance_entry_id"])
  building_tax = await asset_building_tax.load_building_tax_adjustment(session, company_id, dict(period))
  held = any(fond["opening_balance"] > 0 for fond in fonder)
  return {
    "fiscalPeriodId": period_id,
    "fiscalYear": int(period["period_end"][:4]),
    "result": result,
    "taxAdjustments": adjustments,
    "bookedTax": booked_tax,
    "existingFonder": fonder,
    "buildingTaxAdjustment": int(building_tax["net"]),
    "periodStart": period["period_start"],
    "taxYears": [(span["period_start"], span["period_end"]) for span in await repository.fiscal_period_spans(session, company_id)] if held else [],
  }


def fond_uppraekning(state: Mapping[str, Any], pending_returns: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """INK2S 4.6d on the fonder as booked plus the återföringar proposed and not posted yet, the same rule the declaration files
  (tax/ink2/periodiseringsfond_uppraekning.py). In the tax and in the 25 % cap base, like the schablonintäkt."""
  pending = pending_returns or {}
  funds = [
    FondMovement(fond["account_number"], amount_of(fond["opening_balance"]), amount_of(fond["balance"]) - amount_of(pending.get(fond["account_number"])))
    for fond in state["existingFonder"]
  ]
  uppraekning = PeriodiseringsfondUppraekning()
  if has_fond_reversal(funds):
    uppraekning = compute_periodiseringsfond_uppraekning(funds=funds, period_start=state["periodStart"], fiscal_years=state["taxYears"])
  return {
    "amount": uppraekning.amount,
    "reversed": uppraekning.reversed,
    "rows": [
      {
        "accountNumber": row.account_number,
        "cohortYear": row.cohort_year,
        "taxYearStart": row.tax_year_start,
        "reversed": row.reversed,
        "upliftPercent": row.uplift_percent,
      }
      for row in uppraekning.rows
    ],
    "warnings": uppraekning.warnings,
  }


def ateforing_dispositions(state: Mapping[str, Any], options: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """The återföringar and the schablonintäkt on the fonder's opening balance (options: returns, schablonintaktRate):
  {proposals, schablonintaktAmount, uppraekning}."""
  given = options or {}
  ateforing = propose_ateforing(
    state["existingFonder"],
    {
      "returns": given.get("returns"),
      # Resolved lazily: a company without opening fonder never touches the SLR table, so an unmapped year cannot break its bokslut.
      "schablonintakt_rate": resolve_schablonintakt_rate(state["fiscalYear"], state["existingFonder"], given.get("schablonintaktRate")),
    },
  )
  pending_returns: dict[str, Any] = {}
  for proposal in ateforing["proposals"]:
    fond_line = next((line for line in proposal["lines"] if line["debit_amount"] > 0), None)
    if fond_line:
      pending_returns[fond_line["account_number"]] = proposal["amount"]
  return {**ateforing, "uppraekning": fond_uppraekning(state, pending_returns)}


def already_provisioned_avsattning(state: Mapping[str, Any]) -> Decimal:
  """This year's avsättning already booked on its cohort account (it consumes the 25 % cap)."""
  account = get_periodiseringsfond_cohort_account(state["fiscalYear"])
  current = next((fond for fond in state["existingFonder"] if fond["account_number"] == account), None)
  if current is None:
    return Decimal(0)
  return max(Decimal(0), amount_of(current["balance"]) - max(Decimal(0), amount_of(current["opening_balance"])))


def avsattning_disposition(state: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any] | None:
  """The avsättning to periodiseringsfond, or None when this year's avsättning is already booked (a completed decision, never
  topped up on reload).

  The cap base is the skattemässigt resultat före avsättning: resultat före skatt with every posted disposition in it, plus
  `pendingResultEffect` (the result effect of the dispositions proposed before this one but not yet posted: återföring,
  överavskrivningar, SLP), `schablonintaktAmount`, `uppraekningAmount` (INK2S 4.6d) and the tax adjustments. `desiredAmount`
  defaults to the most."""
  if already_provisioned_avsattning(state) > 0:
    return None
  adjustments = state["taxAdjustments"]
  base = (
    amount_of(state["result"]["beforeTax"])
    + amount_of(options["pendingResultEffect"])
    + amount_of(options["schablonintaktAmount"])
    + amount_of(options.get("uppraekningAmount"))
    + amount_of(adjustments["nonDeductibleExpenses"])
    - amount_of(adjustments["nonTaxableIncome"])
    + state["buildingTaxAdjustment"]
    - amount_of(adjustments.get("deficitCarryforward"))
  )
  return propose_avsattning(
    {"skattemassigt_resultat_before_avsattning": base, "desired_amount": options.get("desiredAmount"), "fiscal_year": state["fiscalYear"]}
  )


def bolagsskatt_disposition(state: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any]:
  """Bolagsskatt on the result after every disposition: the posted ones are in the state's result, `pendingResultEffect` carries
  those proposed but not yet posted (+ återföring, + överavskrivningar effect, - avsättning, - SLP). Also schablonintaktAmount and
  uppraekningAmount."""
  adjustments = state["taxAdjustments"]
  return bolagsskatt.calculate_bolagsskatt(
    {
      "result_before_tax": amount_of(state["result"]["beforeTax"]) + amount_of(options["pendingResultEffect"]),
      "manual_adjustments": {
        "non_deductible_expenses": adjustments["nonDeductibleExpenses"],
        "non_taxable_income": adjustments["nonTaxableIncome"],
        "deficit_carryforward": adjustments.get("deficitCarryforward"),
        "schablonintakt_periodiseringsfond": options["schablonintaktAmount"],
        "uppraekning_periodiseringsfond": options.get("uppraekningAmount"),
        # INK2S 4.9, the same figure the declaration files.
        "other": state["buildingTaxAdjustment"],
      },
    }
  )


async def bolagsskatt_on_ledger(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> int:
  """Bolagsskatt on the ledger as it stands, no proposal pending: the real-state tax behind the year-end preview's "no tax booked"
  line (accounted#180). A profit year whose tax computes to 0 kr here (underskottsavdrag, ej skattepliktiga intäkter) has nothing
  to book."""
  period = await repository.disposition_period(session, company_id, fiscal_period_id)
  if period is None:
    raise RuntimeError("Fiscal period not found")
  form = await resolve_company_entity_type(session, company_id)
  state = await load_disposition_state(session, company_id, period, form)
  amount: int = bolagsskatt_disposition(
    state,
    {
      "pendingResultEffect": 0,
      "schablonintaktAmount": ateforing_dispositions(state)["schablonintaktAmount"],
      "uppraekningAmount": fond_uppraekning(state)["amount"],
    },
  )["amount"]
  return amount


async def booked_tax_correction(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> str | None:
  """The year's booked bolagsskatt when it is not the tax this step computes on the ledger and the proposals: the same
  `needs_correction` verdict and words as the Dispositioner card, for a caller that closes the year without the wizard (the MCP
  year-end readiness). None when the tax matches, none is booked, or the form books no corporate tax."""
  proposal = await build_dispositions_proposal(session, company_id, fiscal_period_id)
  for disposition in proposal.get("completedDispositions") or []:
    if disposition["kind"] == "bolagsskatt" and disposition["status"] == "needs_correction":
      return disposition["warnings"][0] if disposition["warnings"] else None
  return None


async def build_dispositions_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """The proposal behind GET /bokslutsdispositioner and the MCP preview tool. The caller picks which proposals to commit via the
  POST endpoint. They come in the user-flow order: p-fond återföring (mandatory), överavskrivningar, p-fond avsättning, SLP,
  bolagsskatt, each step's effect in the next one's base."""
  period = await repository.disposition_period(session, company_id, fiscal_period_id)
  if period is None:
    raise RuntimeError("Fiscal period not found")
  period_id: str = period["id"]
  form = await resolve_company_entity_type(session, company_id, await settings_repository.settings_entity_type(session, company_id))

  if not supports_corporate_tax_dispositions(form):
    # A form without corporate tax dispositions (enskild firma, ideell förening) produces no bookable bokslutsdispositioner:
    # bolagsskatt, periodiseringsfond and SLP are mechanisms of the forms whose profile says so. EF tax mechanisms are
    # declaration-only (enskild_firma/declaration_preview.py): they never produce journal entries, so they have no place here.
    income_statement = await reports.generate_income_statement(session, company_id, period_id)
    return {"entityType": form, "fiscalPeriod": period, "netResultBefore": income_statement["net_result"], "proposals": []}

  proposals: list[dict[str, Any]] = []
  completed: list[dict[str, Any]] = []
  warnings: list[str] = []

  # Dispositions already posted in this period (a partially completed bokslut run) are in the year's result, and the effect of the
  # ones proposed here but not posted yet goes in as pendingResultEffect, so a re-visit previews the amounts the POST books.
  state = await load_disposition_state(session, company_id, period, form)
  adjustments, booked_tax = state["taxAdjustments"], amount_of(state["bookedTax"])
  dividend_question = dividend_confirmation_warning(adjustments)
  if dividend_question:
    warnings.append(dividend_question)
  # The tax this step books rests on 4.14 a too: the declaration's reminder when it is empty and last year ended in an underskott.
  if not amount_of(adjustments.get("deficitCarryforward")) > 0 and not adjustments.get("lossRegister") and uses_ink2(form):
    # The INK2 engine imports closing.service, which imports this module.
    from api.tax.ink2.engine import generate_ink2_declaration

    hint = await prior_year_deficit(
      session, company_id, period, lambda previous_id: generate_ink2_declaration(session, company_id, previous_id, prior_year_check=False)
    )
    if hint:
      warnings.append(prior_year_deficit_warning(hint))

  ateforing = ateforing_dispositions(state)
  proposals += ateforing["proposals"]
  undated = [fond["account_number"] for fond in state["existingFonder"] if fond["cohort_year"] is None and fond["balance"] > 0]
  if undated:
    # The account names no avsättningsår, so the six-year limit (IL 30 kap 7 §) cannot be checked here: said, not left silent.
    warnings.append(
      f"Periodiseringsfond på konto {', '.join(undated)} saknar avsättningsår i kontoplanen. Schablonintäkten är medräknad, men kontrollera "
      + "själv om fonden har nått sexårsgränsen och ska återföras."
    )
  ateforing_total = sum((amount_of(proposal["amount"]) for proposal in ateforing["proposals"]), Decimal(0))
  uppraekning = ateforing["uppraekning"]
  warnings += uppraekning["warnings"]

  excess = await overavskrivningar.calculate_overavskrivningar({"session": session, "company_id": company_id, "fiscal_period": period, "entity_type": form})
  excess_proposal = excess["proposal"]
  if excess.get("warning"):
    warnings.append(excess["warning"])
  if excess_proposal:
    proposals.append(excess_proposal)
  excess_booked = abs(amount_of(excess["currentPeriodChange"]))
  if not excess_proposal and excess["status"] == "ready" and excess_booked >= Decimal("0.01"):
    completed.append(_booked("overavskrivningar", "Förändring av överavskrivningar", excess_booked))
  excess_effect = -amount_of(excess_proposal.get("signedAmount")) if excess_proposal else Decimal(0)

  # SLP already booked is the calculator's: it proposes the remainder only.
  slp = await sarskild_loneskatt.calculate_sarskild_loneskatt(session, company_id, period_id)
  slp_amount = amount_of(slp["amount"]) if slp else Decimal(0)

  # An avsättning already booked in this bokslut is a completed decision: without this, revisiting the page after committing would
  # re-propose the full avsättning and let the user book it twice.
  avsattning = avsattning_disposition(
    state,
    {
      "pendingResultEffect": ateforing_total + excess_effect - slp_amount,
      "schablonintaktAmount": ateforing["schablonintaktAmount"],
      "uppraekningAmount": uppraekning["amount"],
    },
  )
  if avsattning:
    proposals.append(avsattning)
  already_provisioned = already_provisioned_avsattning(state)
  if already_provisioned > 0:
    completed.append(_booked("periodiseringsfond_avsattning", "Avsättning till periodiseringsfond", already_provisioned))
  avsattning_amount = amount_of(avsattning["amount"]) if avsattning else Decimal(0)

  if slp:
    proposals.append(slp)

  # Bolagsskatt is computed on the result after the dispositions above. In preview mode nothing is posted yet, so each proposal's
  # effect on resultat före skatt goes in as pending: + återföring (8819, intäkt), - avsättning (8811, kostnad), - SLP (7533,
  # kostnad). Without this the previewed tax ignores the avsättning (too high) and diverges from what the sequential commit books
  # and from ÅR/INK2.
  tax = bolagsskatt_disposition(
    state,
    {
      "pendingResultEffect": ateforing_total + excess_effect - avsattning_amount - slp_amount,
      "schablonintaktAmount": ateforing["schablonintaktAmount"],
      "uppraekningAmount": uppraekning["amount"],
    },
  )
  pending = _pending_tax_base_dispositions(ateforing["proposals"], excess_proposal, excess_effect, slp, avsattning)
  # The same computation on the ledger as it stands (nothing pending): what the POST books for bolagsskatt when the user skips
  # every proposal above.
  tax_as_booked = bolagsskatt_disposition(
    state,
    {
      "pendingResultEffect": 0,
      "schablonintaktAmount": ateforing["schablonintaktAmount"],
      "uppraekningAmount": fond_uppraekning(state)["amount"],
    },
  )["amount"]
  # The card's tax assumes every pending proposal is booked, so a 0 kr tax can come from a proposal the user may still skip: the
  # wizard lists them and names the ones in zeroedBy (accounted#180).
  tax_basis: dict[str, Any] = {
    "bookedResultBeforeTax": state["result"]["beforeTax"],
    "pending": pending,
    "taxWithProposals": tax["amount"],
    "taxAsBooked": tax_as_booked,
    # The pending proposals that take a tax the ledger carries to 0 kr: only the ones that lower the result (an återföring raises
    # it, and may be mandatory).
    "zeroedBy": [p for p in pending if p["resultEffect"] < 0] if tax["amount"] == 0 and tax_as_booked > 0 else [],
  }
  if booked_tax > 0:
    booked = _booked("bolagsskatt", "Bolagsskatt 20,6 %", booked_tax)
    if booked_tax != tax["amount"]:
      booked |= {"status": "needs_correction", "warnings": [_booked_tax_mismatch_warning(booked_tax, tax_basis)]}
    completed.append(booked)
  elif tax["amount"] > 0:
    proposals.append(tax)
  elif tax_basis["zeroedBy"]:
    # 0 kr only because of proposals the user may still skip. Without this card, skipping them left no way to book the tax in this
    # step, and booking it by hand tripped the mismatch above (crm#1688). The POST recomputes it on the ledger after the
    # dispositions actually booked, and books nothing when that is 0 kr.
    proposals.append({**tax, "description": _zeroed_by_proposals_description(tax_basis) or tax["description"]})

  # Uppskjuten skatt last, in a K3 year: it is not part of the tax base (8940 is income tax: added back with 8900-8989 when booked
  # by hand, and this flow's own posting is year_end, outside the result), and the loss carried forward it may recognise is the
  # bolagsskatt computation's closing underskott.
  deferred = await deferred_tax.build_deferred_tax_proposal(session, company_id, period_id, {"closingDeficit": deferred_tax.closing_deficit_of(tax)})
  if deferred and deferred["proposal"]:
    proposals.append(deferred["proposal"])
  if deferred and deferred["snapshot"]["needsInputs"]:
    warnings.append(
      f"Bokföringen har uppskjuten skatt (netto {js_number(to_double(deferred['snapshot']['opening']))} kr på 2240 och 1370) men inget "
      + "underlag för uppskjuten skatt är sparat för året. Ingen uppskjuten skatt föreslås förrän underlaget är sparat, så att saldot "
      + "inte återförs mot 8940 av misstag (K3 kap. 29)."
    )

  # The fond för utvecklingsutgifter (K3, ÅRL 4 kap. 2 §): an equity transfer, no effect on any figure above.
  fund = await development_fund.build_development_fund_proposal(session, company_id, period_id, form)
  if fund and fund.get("warning"):
    warnings.append(fund["warning"])
  if fund and fund["proposal"]:
    proposals.append(fund["proposal"])

  return {
    "entityType": form,
    "fiscalPeriod": period,
    "netResultBefore": state["result"]["beforeDispositions"],
    "proposals": proposals,
    "taxAdjustments": adjustments,
    "completedDispositions": completed,
    "warnings": warnings,
    **({"deferredTax": deferred["snapshot"]} if deferred else {}),
    "taxBasis": tax_basis,
  }


def _booked(kind: str, label: str, amount: Decimal) -> dict[str, Any]:
  return {"kind": kind, "label": label, "amount": amount, "status": "booked", "warnings": []}


def _pending_tax_base_dispositions(
  ateforing: Iterable[Mapping[str, Any]],
  excess_proposal: Mapping[str, Any] | None,
  excess_effect: Decimal,
  slp: Mapping[str, Any] | None,
  avsattning: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
  """The proposed, unposted dispositions that move the bolagsskatt base, in booking order."""

  def pending(proposal: Mapping[str, Any], kind: str, effect: Decimal) -> dict[str, Any]:
    return {"kind": kind, "label": proposal["label"], "resultEffect": effect}

  moves = [pending(proposal, proposal["kind"], amount_of(proposal["amount"])) for proposal in ateforing]
  if excess_proposal:
    moves.append(pending(excess_proposal, "overavskrivningar", excess_effect))
  moves += [pending(proposal, proposal["kind"], -amount_of(proposal["amount"])) for proposal in (slp, avsattning) if proposal]
  return [move for move in moves if move["resultEffect"] != 0]


def _kr(amount: Any) -> str:
  return format_currency(amount, "SEK", maximum_fraction_digits=0)


def dividend_confirmation_warning(adjustments: Mapping[str, Any]) -> str | None:
  """The question behind an unticked dividend account (crm#1726): the proposal taxes the dividend until the user confirms the
  shares are näringsbetingade. Silent when the user already typed at least that much into the manual "Ej skattepliktiga intäkter"
  field."""
  unconfirmed = [item for item in adjustments["items"] if item.get("needsConfirmation") is True and not item["included"] and item["amount"] > 0]
  total = sum((amount_of(item["amount"]) for item in unconfirmed), Decimal(0))
  if total <= 0:
    return None
  manual = next(
    (amount_of(item["amount"]) for item in adjustments["items"] if item["sourceKey"] == "manual:non_taxable_income" and item["included"]), Decimal(0)
  )
  if manual >= total:
    return None
  accounts = ", ".join(f"konto {item['accountNumber']}: {_kr(item['amount'])}" for item in unconfirmed)
  return (
    f"Utdelning på andelar är bokförd ({accounts}) och räknas som skattepliktig i förslaget. "
    + "Utdelning på näringsbetingade andelar är skattefri (IL 24 kap. 35 §): onoterade andelar som bolaget äger som kapitaltillgång, "
    + "och marknadsnoterade andelar med minst 10 % av rösterna som ägts i minst ett år. "
    + "Är andelarna näringsbetingade, markera kontot under Skattemässiga justeringar så räknas bolagsskatten och periodiseringsfonden om."
  )


def _disposition_list(items: Iterable[Mapping[str, Any]]) -> str:
  """ "Förändring av överavskrivningar (-10 959 kr)": each disposition and its result effect."""
  return ", ".join(f"{item['label']} ({'+' if item['resultEffect'] > 0 else '-'}{_kr(abs(item['resultEffect']))})" for item in items)


def _booked_tax_mismatch_warning(booked_tax: Decimal, basis: Mapping[str, Any]) -> str:
  """A booked bolagsskatt that differs from the preview: which proposals the preview counts on, what the ledger as it stands gives,
  and the one way to line them up (the POST refuses to book bolagsskatt on top of a booked one)."""
  if not basis["pending"]:
    basis_text = f"bokföringen som den ser ut nu ger {_kr(basis['taxWithProposals'])}"
  else:
    basis_text = f"skatten blir {_kr(basis['taxWithProposals'])} om de föreslagna dispositionerna bokförs: {_disposition_list(basis['pending'])}"
    # "Without them" is only a choice when every pending proposal can be skipped: an återföring may be mandatory (the 6th year),
    # and it raises the tax.
    if not any(item["kind"] == "periodiseringsfond_ateforing" for item in basis["pending"]):
      basis_text += f". Utan dem blir skatten {_kr(basis['taxAsBooked'])}"
  return (
    f"Bokförd skatt är {_kr(booked_tax)}, men {basis_text}. "
    + "Storna verifikationen med den bokförda skatten och bokför skatten här i stället, så räknas den på de dispositioner du väljer."
  )


def _zeroed_by_proposals_description(basis: Mapping[str, Any]) -> str | None:
  """The 0 kr bolagsskatt card: which proposals zero it, the tax without them, and how to pay tax this year instead."""
  zeroed = explain_zeroed_tax(basis)
  if zeroed is None:
    return None
  description = f"0 kr om de föreslagna dispositionerna bokförs: {_disposition_list(zeroed.zeroed_by)}."
  if zeroed.tax_without is not None:
    description += f" Utan dem blir skatten {_kr(zeroed.tax_without)}."
  if zeroed.can_skip:
    description += (
      " Överavskrivning och avsättning till periodiseringsfond är frivilliga. Vill du hellre betala skatt i år, "
      + "avmarkera dem (Hoppa över), så räknas skatten om på det som bokförs."
    )
  return description
