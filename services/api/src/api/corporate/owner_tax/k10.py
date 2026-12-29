"""The K10 underlag per delägare and inkomstår, from what the company's books and registers hold and what each owner entered
(k10_owner_inputs; port of src/lib/bolaget/owner-tax/k10.ts):

- shares at the start of the year: the aktiebok replayed to 31 December the year before (IL 57:11: the gränsbelopp is for shares owned at
  the start of the beskattningsår);
- dividend received in the year: the dividend register's split per holder, booked or paid, with a betalningsdag in the year (the rule KU31
  uses);
- löneunderlag: the payroll's cash pay the year before (payroll.py);
- the owner's own cash pay: the payroll employees with the owner's name;
- omkostnadsbelopp: the aktiebok prices plus ovillkorade tillskott (cost_basis.py), or the owner's own figure;
- fåmansföretag: the answer confirmed for KU31, else what the aktiebok suggests.

Only natural persons file K10; a company holder is left out. The computation is k10_math.py. Names and masked identities only."""

from collections.abc import Mapping
from dataclasses import asdict
from decimal import Decimal
from typing import Any, Final, cast

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.zod import js_trim
from api.corporate import people, share_register
from api.corporate.capital import contributions, dividends, ku31
from api.corporate.capital.famans import derive_famansforetag
from api.corporate.capital.values import kr, refused
from api.corporate.owner_tax import payroll as owner_payroll
from api.corporate.owner_tax import repository
from api.corporate.owner_tax.cost_basis import COST_BASIS_GAP_TEXT_SV, CostBasisResult, cost_basis_from_register
from api.corporate.owner_tax.errors import owner_tax_operation
from api.corporate.owner_tax.k10_math import K10Figure, K10FigureSource, K10Result, compute_k10
from api.corporate.owner_tax.k10_parameters import K10_FIRST_YEAR, K10Parameters, k10_parameters, supported_k10_years
from api.corporate.owner_tax.payroll import PayrollEmployeePay, PayrollYear, own_pay_from_payroll
from api.corporate.types import RegisterParty
from api.money import Number, round_ore
from api.parties.collation import sv_key

# What an owner may enter, before they have entered anything.
EMPTY_K10_INPUTS: Final[Mapping[str, Any]] = {
  "saved_dividend_space": Decimal(0),
  "cost_basis_override": None,
  "payroll_base_override": None,
  "own_pay_override": None,
  "uses_basic_amount": True,
  "note": None,
  "updated_at": None,
}
_OVERRIDES: Final = ("cost_basis_override", "payroll_base_override", "own_pay_override")


async def load_k10_inputs(ctx: OperationContext, year: int) -> dict[str, dict[str, Any]]:
  """What each owner entered for the year, by party."""
  return await repository.k10_inputs(ctx.session, ctx.company_id, year)


def _unsupported_reason(year: int) -> str:
  if year < K10_FIRST_YEAR:
    return (
      f"K10-underlaget beräknas med 3:12-reglerna från inkomstår {K10_FIRST_YEAR} (SFS 2025:1361). För {year} gäller de tidigare reglerna; "
      + "använd Skatteverkets K10 för det året."
    )
  return (
    f"Inkomstbasbelopp och statslåneränta för inkomstår {year} är inte inlagda ännu. "
    + f"Underlaget finns för {', '.join(str(y) for y in supported_k10_years())}."
  )


def _figure(amount: Number, source: K10FigureSource, detail_sv: str) -> K10Figure:
  return {"amount": round_ore(amount), "source": source, "detail_sv": detail_sv}


def _payroll_detail(payroll: PayrollYear) -> str:
  if payroll["runs"] == 0 and payroll["opening_balance_amount"] == 0:
    return f"Inga lönekörningar med betalningsdag {payroll['year']} i Fortknox"
  detail = f"Kontant bruttolön i {payroll['runs']} lönekörningar {payroll['year']} i Fortknox"
  return f"{detail}, med ingående saldon från tidigare lönesystem" if payroll["opening_balance_amount"] > 0 else detail


async def _dividends_received(ctx: OperationContext, year: int) -> dict[str, Decimal]:
  """Per holder, the dividends booked or paid with their betalningsdag in the year."""
  registered = await dividends.load_dividends(ctx.session, ctx.company_id)
  of_year = [d["id"] for d in registered if d["status"] in ("booked", "paid") and int(d["payment_date"][:4]) == year]
  received: dict[str, Decimal] = {}
  for rows in (await dividends.load_distributions(ctx.session, ctx.company_id, of_year)).values():
    for row in rows:
      received[row["party_id"]] = round_ore(received.get(row["party_id"], Decimal(0)) + row["amount"])
  return received


def _result(
  params: K10Parameters,
  *,
  shares: int,
  total_shares: int,
  inputs: Mapping[str, Any],
  payroll: PayrollYear,
  own_pay: tuple[Decimal, list[PayrollEmployeePay]],
  cost: CostBasisResult,
  dividend: Decimal,
) -> K10Result:
  year, prior = params.income_year, params.income_year - 1
  own_amount, own_employees = own_pay
  own_detail = f"Lön till {', '.join(e['name'] for e in own_employees)} {prior}" if own_employees else f"Ingen lön med ditt namn {prior}"
  tillskott = f" och ovillkorade aktieägartillskott {kr(cost['contributions_amount'])} kr" if cost["contributions_amount"] > 0 else ""
  cost_detail = f"Aktieboken {kr(cost['register_amount'])} kr{tillskott}{'' if cost['complete'] else ' (ofullständigt)'}"

  def books_or_owner(override: str, own_words: str, books: K10Figure) -> K10Figure:
    return books if inputs[override] is None else _figure(inputs[override], "owner", own_words)

  return compute_k10(
    {
      "params": params,
      "shares_at_start": shares,
      "total_shares_at_start": total_shares,
      "uses_basic_amount": inputs["uses_basic_amount"],
      "payroll_base": books_or_owner(
        "payroll_base_override",
        "Ditt belopp (t.ex. med dotterbolag eller utan lönebidrag)",
        _figure(payroll["total"], "payroll", _payroll_detail(payroll)),
      ),
      "own_pay": books_or_owner("own_pay_override", "Ditt belopp", _figure(own_amount, "payroll", own_detail)),
      "cost_basis": books_or_owner("cost_basis_override", "Ditt belopp", _figure(cost["amount"], "register", cost_detail)),
      "saved_dividend_space": _figure(inputs["saved_dividend_space"], "owner", f"Från din K10 för {prior}"),
      "dividend": _figure(dividend, "ledger", f"{'Bokförd' if dividend > 0 else 'Ingen'} utdelning med betalningsdag {year}"),
    }
  )


def _warnings(
  year: int,
  *,
  name: str,
  inputs: Mapping[str, Any],
  shares: int | None,
  cost: CostBasisResult,
  on_payroll: bool,
  payroll: PayrollYear,
  dividend: Decimal,
) -> list[dict[str, str]]:
  """`shares`: None for a party who held none at the start of the year."""
  out = []
  if not cost["complete"] and inputs["cost_basis_override"] is None and (shares or 0) > 0:
    gaps = " ".join(COST_BASIS_GAP_TEXT_SV[g] for g in cost["gaps"])
    message = f"Omkostnadsbeloppet kan inte räknas fram helt ur aktieboken. {gaps} Ange ditt omkostnadsbelopp."
    out.append({"code": "K10_COST_BASIS_INCOMPLETE", "message_sv": message})
  if not on_payroll and inputs["own_pay_override"] is None and payroll["total"] > 0:
    message = (
      f"Ingen anställd i lönekörningarna {year - 1} har namnet {name or 'på ägaren'}. Ange din och närståendes kontanta lön, annars blir det "
      + "lönebaserade utrymmet 0 kr."
    )
    out.append({"code": "K10_OWN_PAY_UNMATCHED", "message_sv": message})
  if shares is None and dividend > 0:
    message = f"Utdelning utan aktier vid årets ingång: aktierna förvärvades under {year} och ger inget gränsbelopp för året."
    out.append({"code": "K10_NO_SHARES_AT_START", "message_sv": message})
  return out


async def load_k10_year(ctx: OperationContext, year: int) -> dict[str, Any]:
  """The underlag of every natural person who held shares at the start of the year or received a dividend in it. `supported` False, with
  no owners, for a year without published figures."""
  params = k10_parameters(year)
  start_date = f"{year - 1}-12-31"
  register = await share_register.load_share_register_data(ctx, start_date)
  received = await _dividends_received(ctx, year)
  inputs = await load_k10_inputs(ctx, year)
  payroll = await owner_payroll.load_payroll_cash_pay(ctx.session, ctx.company_id, year - 1)
  tillskott = await contributions.load_contributions(ctx)
  settings = await ku31.load_ku31_settings(ctx, year)

  total_shares = register["summary"]["total_shares"]
  holdings = {h["party_id"]: h for h in register["summary"]["holders"]}
  party_ids = list(dict.fromkeys([*holdings, *received]))
  parties = await people.load_register_parties(ctx.session, ctx.company_id, party_ids)
  derivation = derive_famansforetag(list(holdings.values()))
  confirmed = settings["famansforetag"] if settings else None

  def owner_view(params: K10Parameters, party_id: str, party: RegisterParty | None) -> dict[str, Any]:
    holding = holdings.get(party_id)
    name = party["name"] if party else ""
    entered = inputs.get(party_id) or EMPTY_K10_INPUTS
    dividend = received.get(party_id, Decimal(0))
    cost = cost_basis_from_register(
      party_id=party_id, held=holding["ranges"] if holding else [], events=register["events"], as_of=start_date, contributions=tillskott
    )
    own_pay = own_pay_from_payroll(payroll, name)
    shares = holding["shares"] if holding else None
    return {
      "party_id": party_id,
      "name": name,
      # Masked personnummer, never the full one.
      "identity": (party["personnummer_masked"] if party["personnummer_masked"] is not None else party["birth_date"]) if party else None,
      "shares_at_start": shares or 0,
      "dividend_received": dividend,
      "inputs": dict(entered),
      "inputs_saved": party_id in inputs,
      "cost_basis": {
        **{key: cost[key] for key in ("register_amount", "contributions_amount", "amount", "complete", "gaps")},  # type: ignore[literal-required]
        "gaps_sv": [COST_BASIS_GAP_TEXT_SV[g] for g in cost["gaps"]],
      },
      "own_pay_employees": own_pay[1],
      "result": _result(params, shares=shares or 0, total_shares=total_shares, inputs=entered, payroll=payroll, own_pay=own_pay, cost=cost, dividend=dividend),
      "warnings": _warnings(year, name=name, inputs=entered, shares=shares, cost=cost, on_payroll=bool(own_pay[1]), payroll=payroll, dividend=dividend),
    }

  owners: list[dict[str, Any]] = []
  company_holders: list[dict[str, Any]] = []
  for party_id in party_ids:
    party = parties.get(party_id)
    if party and party["kind"] == "company":
      if party_id in holdings:
        company_holders.append({"party_id": party_id, "name": party["name"], "shares": holdings[party_id]["shares"]})
    elif params:
      owners.append(owner_view(params, party_id, party))
  name_order = await sv_key((o["name"] for o in owners), ctx.session)
  owners.sort(key=lambda o: (-o["shares_at_start"], name_order(o["name"])))

  return {
    "income_year": year,
    "supported": params is not None,
    "supported_years": supported_k10_years(),
    # Why there is no underlag for the year.
    "unsupported_reason_sv": None if params else _unsupported_reason(year),
    "parameters": asdict(params) if params else None,
    "start_date": start_date,
    "famansforetag": {
      "value": derivation["derived"] if confirmed is None else confirmed,
      "confirmed": confirmed is not None,
      "top_four_votes_pct": derivation["top_four_votes_pct"],
    },
    "total_shares_at_start": total_shares,
    "payroll": {
      "year": payroll["year"],
      "total": payroll["total"],
      "runs": payroll["runs"],
      "opening_balance_amount": payroll["opening_balance_amount"],
      "employees": len(payroll["employees"]),
    },
    "owners": owners,
    # Company holders at the start of the year: no K10 for them.
    "company_holders": company_holders,
  }


def _entered(current: Mapping[str, Any], input_: Mapping[str, Any]) -> dict[str, Any]:
  """The owner's figures after `input_`: a field not sent keeps its value, None clears an override or the note."""
  after = dict(current)
  for key in ("saved_dividend_space", "uses_basic_amount"):
    if input_.get(key) is not None:
      after[key] = input_[key]
  after["saved_dividend_space"] = round_ore(after["saved_dividend_space"])
  for key in _OVERRIDES:
    if key in input_:
      after[key] = None if input_[key] is None else round_ore(input_[key])
  if "note" in input_:
    after["note"] = js_trim(input_["note"] or "") or None
  return after


def _owner_in(view: Mapping[str, Any], party_id: str) -> dict[str, Any] | None:
  return cast("dict[str, Any] | None", next((o for o in view["owners"] if o["party_id"] == party_id), None))


@owner_tax_operation
async def save_k10_inputs(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Save what an owner enters for a year (`input_` a K10InputsBody with party_id and income_year). The answer carries the K10 underlag
  recomputed with the new figures."""
  party_id, year = input_["party_id"], input_["income_year"]
  if not k10_parameters(year):
    return refused("K10_YEAR_UNSUPPORTED", _unsupported_reason(year))
  owner = _owner_in(await load_k10_year(ctx, year), party_id)
  if owner is None:
    return refused("K10_OWNER_NOT_FOUND")
  after = _entered(owner["inputs"], input_)
  values = {key: value for key, value in after.items() if key != "updated_at"}
  if dry_run:
    before = {key: value for key, value in owner["inputs"].items() if key != "updated_at"}
    preview = {"party": {"party_id": party_id, "name": owner["name"]}, "income_year": year, "before": before, "after": values}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  await repository.upsert_k10_inputs(ctx.session, ctx.company_id, party_id, year, **values, updated_by=ctx.user_id)
  saved = _owner_in(await load_k10_year(ctx, year), party_id)
  data = {"party_id": party_id, "income_year": year, "inputs": saved["inputs"] if saved else after, "result": saved["result"] if saved else None}
  return OperationOutcome(ok=True, data=data)
