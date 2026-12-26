"""Överavskrivningar (src/lib/bokslut/reserves/overavskrivningar-calculator.ts and overavskrivningar-service.ts): the lawful closing
reserve on 2153 for machinery and inventory, and the entry that moves the books there."""

import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import depreciation_postings, repository, settings_repository, tax_depreciation_election
from api.closing.asset_service import list_assets
from api.closing.tax_depreciation import TaxDepreciationCohort, compute_tax_depreciation, fiscal_period_months
from api.companies.entity_type import is_entity_type, resolve_company_entity_type, supports_corporate_tax_dispositions
from api.money import round_ore, to_double
from api.reports import service as reports
from api.tax.ink2.balances import amount_of, closing_net_debit, opening_net_credit

_ZERO = Decimal(0)


# ── The entry (overavskrivningar-service.ts) ─────────────────────


class _Category(NamedTuple):
  expense: str
  accumulated: str
  label: str


# The 88xx förändring account always pairs with its 21xx ackumulerade account, so the verifikation flows into the right INK2R field.
_CATEGORIES = {
  "machinery_equipment": _Category("8853", "2153", "maskiner & inventarier"),
  "building": _Category("8852", "2152", "byggnader"),
  "immaterial": _Category("8851", "2151", "immateriella tillgångar"),
  "group": _Category("8850", "2150", "samlingskonto"),
}


def propose_overavskrivningar(input_: Mapping[str, Any]) -> dict[str, Any] | None:
  """The entry for a change of the reserve, None for no change. `input_`: additionalAmount (positive raises the reserve: debet
  88xx; negative releases it), category (machinery_equipment by default) and computation (shown in the UI as it is)."""
  amount = round_ore(input_["additionalAmount"])
  if amount == 0:
    return None
  expense, accumulated, label = _CATEGORIES[input_.get("category") or "machinery_equipment"]
  computation = {**(input_.get("computation") or {}), "additionalAmount": amount}

  if amount > 0:
    return {
      "kind": "overavskrivningar",
      "label": f"Ökning av överavskrivningar ({label})",
      "description": f"Debet {expense}, kredit {accumulated}. Bokför skattemässig avskrivning utöver planenlig.",
      "amount": amount,
      "signedAmount": amount,
      "lines": [
        {"account_number": expense, "debit_amount": amount, "credit_amount": 0, "line_description": "Förändring av överavskrivningar"},
        {"account_number": accumulated, "debit_amount": 0, "credit_amount": amount, "line_description": "Ackumulerade överavskrivningar"},
      ],
      "warnings": [],
      "computation": computation,
    }

  released = -amount
  return {
    "kind": "overavskrivningar",
    "label": f"Upplösning av överavskrivningar ({label})",
    "description": f"Debet {accumulated}, kredit {expense}. Återför tidigare gjord överavskrivning.",
    "amount": released,
    "signedAmount": amount,
    "lines": [
      {"account_number": accumulated, "debit_amount": released, "credit_amount": 0, "line_description": "Upplösning ackumulerade överavskrivningar"},
      {"account_number": expense, "debit_amount": 0, "credit_amount": released, "line_description": "Förändring av överavskrivningar"},
    ],
    "warnings": ["Negativ förändring återför tidigare överavskrivning och ökar skattepliktigt resultat."],
    "computation": computation,
    "required": True,
  }


# ── The calculation (overavskrivningar-calculator.ts) ────────────

_RESERVE_ACCOUNT = "2153"
_RECONCILIATION_TOLERANCE = Decimal("0.01")
_FULL_DEPRECIATION_MONTHS = 60
_COHORT_PERIODS = 5
_ELIGIBLE_CATEGORIES = frozenset({"machinery", "equipment", "vehicle", "computer", "other_tangible"})

_RULE_30 = "30-regeln"
_RULE_20 = "20-regeln"

_NOT_APPLICABLE = {
  "status": "not_applicable",
  "proposal": None,
  "currentReserve": _ZERO,
  "currentPeriodChange": _ZERO,
  "targetReserve": _ZERO,
  "maximumSignedChange": _ZERO,
}


class _Blocked(Exception):
  """The books or the register cannot carry a calculation; the message is the warning shown."""


class _Reserve(NamedTuple):
  """2153, credit-positive."""

  opening: Decimal
  current: Decimal
  period_change: Decimal


async def calculate_overavskrivningar(input_: Mapping[str, Any]) -> dict[str, Any]:
  """The maximum lawful closing reserve for machinery and inventory: {status (ready, not_applicable or blocked), proposal,
  currentReserve, currentPeriodChange, targetReserve, maximumSignedChange, and selectedRule or warning}. `input_`: session,
  company_id, fiscal_period {id, period_start, period_end} and entity_type (read when left out).

  The ledger is authoritative for book value and the existing reserve; the asset register supplies acquisition cohorts and disposal
  proceeds. The two must reconcile before a proposal is allowed."""
  session: AsyncSession = input_["session"]
  company_id: UUID = input_["company_id"]
  period: Mapping[str, Any] = input_["fiscal_period"]
  form = input_.get("entity_type")
  if form is None:
    form = await resolve_company_entity_type(session, company_id, await settings_repository.read_settings_entity_type(session, company_id))
  # Räkenskapsenlig avskrivning (IL 18 kap) is a corporate-tax disposition: a form that offers none, or that is not known, has none.
  if not is_entity_type(form) or not supports_corporate_tax_dispositions(form):
    return dict(_NOT_APPLICABLE)

  rows = (await reports.generate_trial_balance(session, company_id, period["id"], closing_entry="include"))["rows"]
  assets = await list_assets(session, company_id)
  cohort_periods = await _cohort_periods(session, company_id, period)
  reserve = _reserve(rows)
  try:
    return await _calculate(session, company_id, period, rows, assets, cohort_periods, reserve)
  except _Blocked as blocked:
    return {
      "status": "blocked",
      "warning": str(blocked),
      "proposal": None,
      "currentReserve": reserve.current,
      "currentPeriodChange": reserve.period_change,
      "targetReserve": reserve.current,
      "maximumSignedChange": _ZERO,
    }


async def _calculate(
  session: AsyncSession,
  company_id: UUID,
  period: Mapping[str, Any],
  rows: Sequence[Mapping[str, Any]],
  assets: Iterable[Mapping[str, Any]],
  cohort_periods: Sequence[Mapping[str, Any]],
  reserve: _Reserve,
) -> dict[str, Any]:
  start, end = period["period_start"], period["period_end"]
  relevant = [a for a in assets if _is_eligible_asset(a) and a["acquisition_date"] <= end and (not a["disposed_at"] or a["disposed_at"] >= start)]
  active_at_end = [a for a in relevant if not a["disposed_at"] or a["disposed_at"] > end]

  ledger_gross = round_ore(_total(closing_net_debit(row) for row in rows if _is_eligible_acquisition_account(row["account_number"])))
  # In doubles, as Accounted compares: a gap of exactly one öre falls on either side of the tolerance.
  if abs(to_double(ledger_gross) - to_double(_cost(active_at_end))) > float(_RECONCILIATION_TOLERANCE):
    raise _Blocked("Anläggningsregistret stämmer inte mot bokförda anskaffningsvärden i 12xx. Stäm av registret innan överavskrivningar beräknas.")
  if not relevant:
    if reserve.current <= 0:
      return dict(_NOT_APPLICABLE)
    computation = {"openingReserve": reserve.opening, "closingBookValue": 0, "taxResidual": 0, "reason": "no_remaining_assets"}
    return _ready(reserve, _ZERO, _RULE_20, computation)

  if any(a["depreciation_method"] != "linear" for a in relevant):
    raise _Blocked(
      "Automatisk överavskrivning kräver planenlig linjär avskrivning för hela 12xx-gruppen. Tillgångar med 30 %, 20 % eller "
      + "restvärdeavskrivning måste hanteras enligt samma valda skattemetod."
    )
  annual = await depreciation_postings.propose_annual_postings(session, company_id, period["id"])
  if any(_is_eligible_asset(item["asset"]) and not item["existingJournalEntryId"] for item in annual["items"]):
    raise _Blocked("Bokför de planenliga avskrivningarna först. Därefter kan överavskrivningen beräknas på rätt bokfört restvärde.")

  accounts = {a[column] for a in relevant for column in ("bas_asset_account", "bas_accumulated_account")}
  asset_rows = [row for row in rows if row["account_number"] in accounts]
  opening_book_value = round_ore(_total(-opening_net_credit(row) for row in asset_rows))
  closing_book_value = round_ore(_total(closing_net_debit(row) for row in asset_rows))
  if min(opening_book_value, closing_book_value) < -_RECONCILIATION_TOLERANCE:
    raise _Blocked("Bokfört restvärde för maskiner och inventarier är negativt. Rätta bokföringen innan överavskrivningar beräknas.")

  additions = _cost(a for a in relevant if start <= a["acquisition_date"] <= end)
  disposals = round_ore(
    _total(
      max(_ZERO, amount_of(a["disposed_proceeds"]) - amount_of(a["disposed_proceeds_vat"]))
      for a in relevant
      if a["disposed_at"] and start <= a["disposed_at"] <= end
    )
  )
  opening_tax_value = max(_ZERO, round_ore(opening_book_value - reserve.opening))

  # IL 18 kap. 13-17 §§: both räkenskapsenliga alternatives, the 30-rule on the opening tax value and the 20-rule on the cohorts.
  alternatives = {
    alternative["rule"]: alternative["closingTaxValue"]
    for alternative in compute_tax_depreciation(
      method="rakenskapsenlig",
      selected_rule="huvudregel_30",
      opening_tax_value=opening_tax_value,
      additions=additions,
      disposals=disposals,
      period_months=fiscal_period_months(start, end),
      cohorts=_cohorts(active_at_end, cohort_periods, end),
    )["alternatives"]
  }
  residual_30, residual_20 = alternatives["huvudregel_30"], alternatives["kompletteringsregel_20"]
  elected = await _elected_tax_value(session, company_id, period["id"])
  # Without an election, the more favourable rule: the lowest permitted residual.
  residual, rule = elected or min((residual_30, _RULE_30), (residual_20, _RULE_20), key=lambda choice: choice[0])
  target = max(_ZERO, min(closing_book_value, round_ore(closing_book_value - residual)))
  return _ready(
    reserve,
    target,
    rule,
    {
      "openingBookValue": opening_book_value,
      "openingReserve": reserve.opening,
      "openingTaxValue": opening_tax_value,
      "additions": additions,
      "disposals": disposals,
      "closingBookValue": closing_book_value,
      "rule30Residual": residual_30,
      "rule20Residual": residual_20,
      "elected": elected is not None,
      "taxResidual": residual,
      "selectedRule": rule,
      "targetReserve": target,
    },
  )


async def _elected_tax_value(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> tuple[Decimal, str] | None:
  """The company's saved election, None without one: räkenskapsenlig avskrivning requires the tax deduction to equal what the books
  show, so book value net of 2153 has to be the elected closing tax value."""
  election = await tax_depreciation_election.load_tax_depreciation_view(session, company_id, fiscal_period_id)
  snapshot = election["snapshot"]
  if not snapshot:
    return None
  if snapshot["method"] == "restvarde":
    raise _Blocked(
      "Den valda skattemässiga metoden är restvärdeavskrivning (IL 18 kap. 13 § st. 3), som inte kräver överensstämmelse med "
      + "bokföringen. Överavskrivningen beräknas därför inte automatiskt."
    )
  if election["isStale"] or election["status"] != "ready":
    raise _Blocked(
      "Den sparade skattemässiga avskrivningen stämmer inte längre mot underlaget. Spara om valet under Skattemässig avskrivning "
      + "innan överavskrivningen beräknas."
    )
  return snapshot["closingTaxValue"], _RULE_20 if snapshot["selectedRule"] == "kompletteringsregel_20" else _RULE_30


def _cohorts(assets: Iterable[Mapping[str, Any]], periods: Sequence[Mapping[str, Any]], period_end: str) -> list[TaxDepreciationCohort]:
  """The 20-rule's cohorts: acquisition cost per fiscal period, newest first, with the months from the start of that period to the
  end of this one."""
  costs = [_ZERO] * len(periods)
  for asset in assets:
    acquired = asset["acquisition_date"]
    index = next((i for i, p in enumerate(periods) if p["period_start"] <= acquired <= p["period_end"]), None)
    if index is not None:
      costs[index] += amount_of(asset["acquisition_cost"])
    elif _months_between(acquired, period_end) < _FULL_DEPRECIATION_MONTHS:
      raise _Blocked(
        "Tidigare räkenskapsperioder saknas för en tillgång som ännu omfattas av 20-regeln. Komplettera periodhistoriken innan " + "överavskrivningar beräknas."
      )
  months = [fiscal_period_months(p["period_start"], p["period_end"]) for p in periods]
  return [
    TaxDepreciationCohort(label=period["id"], acquisitionCost=cost, elapsedMonths=sum(months[: index + 1]))
    for index, (period, cost) in enumerate(zip(periods, costs, strict=True))
    if cost > 0
  ]


def _ready(reserve: _Reserve, target: Decimal, rule: str, computation: dict[str, Any]) -> dict[str, Any]:
  most = round_ore(target - reserve.current)
  # A posting in the period records the user's optional deduction choice, so no further increase is proposed on reload. The release
  # of a reserve above the lawful target stays mandatory.
  already_chosen = most > 0 and abs(reserve.period_change) > _RECONCILIATION_TOLERANCE
  return {
    "status": "ready",
    "proposal": propose_overavskrivningar({"additionalAmount": _ZERO if already_chosen else most, "computation": computation}),
    "currentReserve": reserve.current,
    "currentPeriodChange": reserve.period_change,
    "targetReserve": target,
    "maximumSignedChange": most,
    "selectedRule": rule,
  }


def _reserve(rows: Sequence[Mapping[str, Any]]) -> _Reserve:
  row = next((row for row in rows if row["account_number"] == _RESERVE_ACCOUNT), None)
  if row is None:
    return _Reserve(_ZERO, _ZERO, _ZERO)
  moved = amount_of(row["period_credit"]) - amount_of(row["period_debit"])
  return _Reserve(round_ore(opening_net_credit(row)), round_ore(-closing_net_debit(row)), round_ore(moved))


async def _cohort_periods(session: AsyncSession, company_id: UUID, current: Mapping[str, Any]) -> list[Mapping[str, Any]]:
  """The fiscal periods the 20-rule reaches back over, this one included, newest first."""
  spans: list[Mapping[str, Any]] = [span for span in await repository.fiscal_period_spans(session, company_id) if span["period_end"] <= current["period_end"]]
  return sorted(spans, key=lambda span: span["period_end"], reverse=True)[:_COHORT_PERIODS]


def _is_eligible_asset(asset: Mapping[str, Any]) -> bool:
  return asset["category"] in _ELIGIBLE_CATEGORIES and _is_eligible_acquisition_account(asset["bas_asset_account"])


def _is_eligible_acquisition_account(account: str) -> bool:
  """12xx less the pågående nyanläggningar (128x), 1291 and the ackumulerade accounts (8 and 9)."""
  return re.fullmatch(r"12[0-9][0-7]", account) is not None and not account.startswith("128") and account != "1291"


def _months_between(start: str, end: str) -> int:
  return (int(end[:4]) - int(start[:4])) * 12 + int(end[5:7]) - int(start[5:7])


def _cost(assets: Iterable[Mapping[str, Any]]) -> Decimal:
  return round_ore(_total(amount_of(asset["acquisition_cost"]) for asset in assets))


def _total(amounts: Iterable[Decimal]) -> Decimal:
  return sum(amounts, _ZERO)
