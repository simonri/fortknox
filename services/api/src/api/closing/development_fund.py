"""Fond för utvecklingsutgifter (ÅRL 4 kap. 2 § andra stycket and 8 §; K3 18.3A): an aktiebolag or ekonomisk förening that
capitalises its own development expenditure moves the same amount from free equity to a restricted fund (2089), even with an
ansamlad förlust, and moves it back as the asset is written off, written down or disposed of
(src/lib/bokslut/development-fund.ts).

The fund follows the company's OWN development: the register's assets marked own_development (capitalised under the K3
aktiveringsmodell, on BAS kontogrupp 101). Not everything on 1010-1019: the register used to put every K3 intangible there,
purchased licences included, and a purchased intangible carries no fund. The year-end proposal posts the year's gross
movements against the form's balanserat resultat (2091 for an aktiebolag), the movements the equity note shows:
  - to the fund: the year's capitalisations, and what catches the fund up to the own development's carrying amount at the
    start of the year;
  - from the fund: ONLY the year's depreciation, write-down and disposal of marked assets (ÅRL 4 kap. 8 §), their opening
    carrying amount plus the year's capitalisations less their closing carrying amount. A fund larger than the own
    development it stands for is never released on its own: that excess is not something 8 § lets go.

Nothing is proposed, and a warning says what to do, while the register cannot say what the fund stands for: an unmarked asset
on 1010-1019, an amount on 1010-1019 the register does not hold (an SIE import, a voucher booked by hand), or a fund on 2089
with no marked asset at all.

K3 years only, for a company on the aktiveringsmodell (K3 18.7): under K2 own development may not be capitalised at all
(BFNAR 2016:10 10.4). The figures and the proposal keep Accounted's keys, as every bokslutsdisposition does."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.asset_carrying_amount import load_carrying_amounts_at
from api.closing.asset_disposal import voucher_line
from api.closing.asset_register import is_own_development_account
from api.closing.asset_service import list_assets
from api.closing.component_depreciation import components_of, has_components
from api.closing.depreciation_postings import propose_annual_postings
from api.closing.plan_calendar import add_days_iso
from api.common.format import intl_decimal
from api.common.js_json import js_number
from api.common.shared_types import EntityType
from api.companies.accounting_framework import resolve_accounting_framework
from api.companies.entity_type import requires_development_fund, retained_result_account
from api.money import round_ore, to_double
from api.reports import service as reports

DEVELOPMENT_FUND_ACCOUNT = "2089"

_ZERO = Decimal(0)
# Below this two amounts are the same, in öre.
_HALF_ORE = Decimal("0.005")

type _Rows = Sequence[Mapping[str, Any]]


class DevelopmentFundFigures(TypedDict):
  """The fund's movements for one year."""

  # Carrying amount of the marked own development at the start of the year.
  openingCarrying: Decimal
  # Carrying amount of the marked own development at the balansdag.
  carryingAmount: Decimal
  # The fund on 2089 at the start of the year.
  fund: Decimal
  # Own development capitalised in the year.
  capitalised: Decimal
  # The year's depreciation, net write-down and disposals of the own development.
  writtenOff: Decimal
  # Transferred to the fund: the capitalisations, the catch-up, a reversed write-down.
  toFund: Decimal
  # Transferred back: the year's write-offs, never more (ÅRL 4 kap. 8 §).
  fromFund: Decimal
  # What the fund held beyond the own development at the start of the year: kept, not released.
  excess: Decimal


def development_fund_figures(*, opening_carrying: Decimal, carrying_amount: Decimal, capitalised: Decimal, opening_fund: Decimal) -> DevelopmentFundFigures:
  opening = round_ore(max(_ZERO, opening_carrying))
  carrying = round_ore(max(_ZERO, carrying_amount))
  acquired = round_ore(max(_ZERO, capitalised))
  fund = round_ore(opening_fund)
  # What the own development lost in the year: depreciation, net write-down and disposals (negative when a reversed
  # write-down outweighs them).
  written_off = opening + acquired - carrying
  return {
    "openingCarrying": opening,
    "carryingAmount": carrying,
    "fund": fund,
    "capitalised": acquired,
    "writtenOff": written_off,
    "toFund": acquired + max(_ZERO, opening - fund) + max(_ZERO, -written_off),
    "fromFund": max(_ZERO, written_off),
    "excess": max(_ZERO, fund - opening),
  }


def development_fund_lines(figures: DevelopmentFundFigures, free_equity_account: str) -> list[dict[str, Any]]:
  lines: list[dict[str, Any]] = []
  if figures["toFund"] >= _HALF_ORE:
    lines += [
      voucher_line(free_equity_account, "Överföring till fond för utvecklingsutgifter", debit=figures["toFund"]),
      voucher_line(DEVELOPMENT_FUND_ACCOUNT, "Aktiverade utvecklingsutgifter (ÅRL 4 kap. 2 §)", credit=figures["toFund"]),
    ]
  if figures["fromFund"] >= _HALF_ORE:
    description = "Avskrivna, nedskrivna eller avyttrade utvecklingsutgifter (ÅRL 4 kap. 8 §)"
    lines += [
      voucher_line(DEVELOPMENT_FUND_ACCOUNT, description, debit=figures["fromFund"]),
      voucher_line(free_equity_account, "Överföring från fond för utvecklingsutgifter", credit=figures["fromFund"]),
    ]
  return lines


def ledger_development_carrying(rows: _Rows) -> Decimal:
  """The carrying amount the ledger holds on 1010-1019 at the balansdag."""
  held = (row["closing_debit"] - row["closing_credit"] for row in rows if is_own_development_account(row["account_number"]))
  return round_ore(sum(held, _ZERO))


def _fund_balance(rows: _Rows, side: Literal["opening", "closing"]) -> Decimal:
  held = (row[f"{side}_credit"] - row[f"{side}_debit"] for row in rows if row["account_number"] == DEVELOPMENT_FUND_ACCOUNT)
  return round_ore(sum(held, _ZERO))


def _acquired_within(asset: Mapping[str, Any], period: Mapping[str, Any]) -> Decimal:
  """Cost of an asset (or of its components) acquired within the year."""
  acquisitions = (
    [(component.acquisition_date, component.cost) for component in components_of(asset)]
    if has_components(asset)
    else [(asset["acquisition_date"], asset["acquisition_cost"] or _ZERO)]
  )
  return round_ore(sum((cost for day, cost in acquisitions if period["period_start"] <= day <= period["period_end"]), _ZERO))


def _on_books_at(asset: Mapping[str, Any], day: str) -> bool:
  """On the books at the end of the day: acquired by it, not disposed by it."""
  return asset["acquisition_date"] <= day and not (asset["disposed_at"] and asset["disposed_at"] <= day)


def _kr(amount: Decimal) -> str:
  return f"{intl_decimal(amount, maximum_fraction_digits=2)} kr"


@dataclass(frozen=True)
class _Register:
  """The register's assets on 1010-1019 during the year, with what they stand for."""

  in_year: Sequence[Mapping[str, Any]]
  opening_carrying: Decimal
  own_carrying: Decimal
  carrying: Decimal
  capitalised: Decimal

  @property
  def unmarked(self) -> list[Mapping[str, Any]]:
    return [asset for asset in self.in_year if not asset["own_development"]]


async def _load_register(session: AsyncSession, company_id: UUID, period: Mapping[str, Any]) -> _Register:
  start, end = period["period_start"], period["period_end"]
  opening_day = add_days_iso(start, -1)
  in_year = [
    asset
    for asset in await list_assets(session, company_id)
    if is_own_development_account(asset["bas_asset_account"])
    and asset["acquisition_date"] <= end
    and not (asset["disposed_at"] and asset["disposed_at"] < start)
  ]
  own = [asset for asset in in_year if asset["own_development"]]
  closing = await load_carrying_amounts_at(session, company_id, [asset for asset in in_year if _on_books_at(asset, end)], end)
  opening = await load_carrying_amounts_at(session, company_id, [asset for asset in own if _on_books_at(asset, opening_day)], opening_day)
  return _Register(
    in_year=in_year,
    opening_carrying=round_ore(sum(opening.values(), _ZERO)),
    own_carrying=round_ore(sum((closing.get(asset["id"], _ZERO) for asset in own), _ZERO)),
    carrying=round_ore(sum(closing.values(), _ZERO)),
    capitalised=sum((_acquired_within(asset, period) for asset in own), _ZERO),
  )


async def build_development_fund_proposal(session: AsyncSession, company_id: UUID, fiscal_period_id: str, form: EntityType) -> dict[str, Any] | None:
  """The fund's year-end transfer as {proposal, figures, warning}, a warning (with what to do) when it cannot be proposed, or
  None when the fund does not apply (a form without one, a K2 year, nothing on 1010-1019 and no fund)."""
  if not requires_development_fund(form) or await resolve_accounting_framework(session, company_id, fiscal_period_id) != "k3":
    return None
  rows = (await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include"))["rows"]
  try:
    found = await repository.fiscal_period_or_raise(session, company_id, UUID(str(fiscal_period_id)))
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa räkenskapsåret: {error}") from error
  if found is None:
    return None
  register = await _load_register(session, company_id, {"period_start": found.period_start, "period_end": found.period_end})

  opening_fund, closing_fund = _fund_balance(rows, "opening"), _fund_balance(rows, "closing")
  ledger = ledger_development_carrying(rows)
  if not (ledger or register.in_year or opening_fund or closing_fund):
    return None
  figures = development_fund_figures(
    opening_carrying=register.opening_carrying,
    carrying_amount=register.own_carrying,
    capitalised=register.capitalised,
    opening_fund=opening_fund,
  )
  held_back = _register_cannot_say(register, ledger, closing_fund) or await _not_ready(session, company_id, fiscal_period_id)
  if held_back:
    return _outcome(figures, held_back)

  # What the year's transfer already moved on 2089, by this flow or by hand.
  change, moved = figures["toFund"] - figures["fromFund"], closing_fund - opening_fund
  if moved and moved != change:
    return _outcome(
      figures,
      f"Konto 2089 har redan bokförts med {_kr(moved)} under året, men årets överföring ska vara {_kr(change)}. "
      + "Kontrollera verifikationerna på konto 2089 och rätta dem; fonden föreslås inte ovanpå det som redan är bokfört.",
    )
  lines = [] if moved else development_fund_lines(figures, retained_result_account(form))
  return _outcome(figures, _excess_warning(figures["excess"]), _proposal(figures, change, lines) if lines else None)


def _outcome(figures: DevelopmentFundFigures, warning: str | None, proposal: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"proposal": proposal, "figures": figures, "warning": warning}


def _register_cannot_say(register: _Register, ledger: Decimal, closing_fund: Decimal) -> str | None:
  """Why the register cannot say what is own development: everything is held back."""
  if register.unmarked:
    names = ", ".join(asset["name"] for asset in register.unmarked)
    return (
      f"Anläggningsregistret har tillgångar på konto 1010-1019 som inte är markerade som eget utvecklingsarbete: {names}. "
      + "Fonden för utvecklingsutgifter följer bara eget utvecklingsarbete (ÅRL 4 kap. 2 §) och föreslås inte förrän det är utrett. "
      + "Öppna tillgången i anläggningsregistret och markera den som eget utvecklingsarbete om den är det; är den förvärvad hör den hemma på konto 1090."
    )
  if ledger != register.carrying:
    return (
      f"Konto 1010-1019 har ett redovisat värde på {_kr(ledger)} men anläggningsregistret förklarar {_kr(register.carrying)}. "
      + "Fonden för utvecklingsutgifter föreslås bara när hela beloppet på kontona finns i anläggningsregistret och är markerat "
      + "som eget utvecklingsarbete (ÅRL 4 kap. 2 och 8 §§). Registrera tillgångarna i anläggningsregistret och markera det egna utvecklingsarbetet."
    )
  if not register.in_year:
    return (
      f"Konto 2089 har en fond för utvecklingsutgifter på {_kr(closing_fund)} men anläggningsregistret har inget eget utvecklingsarbete. "
      + "Fonden minskas bara i takt med att det egna utvecklingsarbetet skrivs av, skrivs ned eller avyttras (ÅRL 4 kap. 8 §), så inget föreslås. "
      + "Registrera tillgångarna och markera dem som eget utvecklingsarbete, eller rätta fonden för hand om den är fel."
    )
  return None


async def _not_ready(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> str | None:
  """What to do first: choose the aktiveringsmodell, then post the year's depreciation (the fund follows the carrying amount
  after it)."""
  try:
    _, model = await repository.development_policy(session, company_id)
  except SQLAlchemyError as error:
    raise RuntimeError(f"Kunde inte läsa redovisningsprinciperna: {error}") from error
  if model != "capitalise":
    return (
      "Eget utvecklingsarbete finns i anläggningsregistret men aktiveringsmodellen för internt upparbetade immateriella tillgångar är inte vald "
      + "(K3 punkt 18.7). Välj modell under Inställningar, Bokföring; fonden för utvecklingsutgifter föreslås därefter."
    )
  items = (await propose_annual_postings(session, company_id, fiscal_period_id))["items"]
  if any(is_own_development_account(item["asset"]["bas_asset_account"]) and not item["existingJournalEntryId"] for item in items):
    return "Bokför årets avskrivningar på utvecklingsutgifterna först; fonden för utvecklingsutgifter föreslås därefter."
  return None


def _excess_warning(excess: Decimal) -> str | None:
  if not excess:
    return None
  return (
    f"Fonden för utvecklingsutgifter var vid årets början {_kr(excess)} större än det egna utvecklingsarbetets redovisade värde. "
    + "Det beloppet förs inte tillbaka automatiskt: fonden minskas bara när det egna utvecklingsarbetet skrivs av, skrivs ned eller avyttras "
    + "(ÅRL 4 kap. 8 §). Kontrollera fonden."
  )


def _proposal(figures: DevelopmentFundFigures, change: Decimal, lines: list[dict[str, Any]]) -> dict[str, Any]:
  to_fund, from_fund, capitalised = (js_number(to_double(amount)) for amount in (figures["toFund"], figures["fromFund"], figures["capitalised"]))
  return {
    "kind": "fond_for_utvecklingsutgifter",
    "label": "Fond för utvecklingsutgifter",
    "description": (
      f"Till fonden {to_fund} kr (årets aktiverade egna utvecklingsutgifter {capitalised} kr), "
      + f"från fonden {from_fund} kr (årets avskrivningar, nedskrivningar och avyttringar av eget utvecklingsarbete, ÅRL 4 kap. 8 §), "
      + "mot balanserat resultat."
    ),
    "amount": abs(change),
    "signedAmount": change,
    "lines": lines,
    "warnings": [],
    "computation": {**figures},
  }
