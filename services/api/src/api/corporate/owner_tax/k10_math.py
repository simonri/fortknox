"""The K10 underlag for one delägare and one inkomstår, under the 3:12 rules after SFS 2025:1361 (IL 57 kap.; figures in
k10_parameters.py; port of src/lib/bolaget/owner-tax/k10-math.ts). Pure: the inputs come from the company's books and registers (k10.py)
and from what the owner entered; every line names its figure and its source.

  grundbelopp            = 4 IBB x the owner's shares / all shares, at the start of the year (only in one company)
  lönebaserat utrymme    = 50 % x (owner's share x löneunderlag - 8 IBB), at least 0, at most 50 x own cash pay
  ränta                  = (omkostnadsbelopp - 100 000) x (SLR + 9 pp), at least 0
  årets gränsbelopp      = the three above
  gränsbelopp            = årets gränsbelopp + sparat utdelningsutrymme (carried without uplift)
  utdelning within it    : 2/3 taxable in kapital (20 % effective)
  utdelning above it     : tjänst up to 90 IBB, kapital above that
  sparat utdelningsutrymme to next year = gränsbelopp - utdelning, at least 0

We produce the underlag; the owner files K10 with their own declaration."""

from decimal import Decimal
from typing import Final, Literal, TypedDict, get_args

from api.common.format import intl_decimal
from api.corporate.owner_tax.k10_parameters import (
  BASIC_AMOUNT_IBB,
  COST_BASIS_THRESHOLD,
  INTEREST_MARGIN_PP,
  OWN_PAY_CAP_MULTIPLE,
  PAYROLL_DEDUCTION_IBB,
  PAYROLL_SHARE,
  SERVICE_CEILING_IBB,
  K10Parameters,
)
from api.money import Number, round_ore, to_double

type K10FigureSource = Literal["register", "payroll", "ledger", "owner", "rule", "computed"]


class K10Figure(TypedDict):
  amount: Decimal
  source: K10FigureSource
  # Where the figure comes from, in Swedish (e.g. "Lönekörningar 2025 i Fortknox").
  detail_sv: str


class K10Input(TypedDict):
  params: K10Parameters
  # The owner's shares at the start of the inkomstår.
  shares_at_start: int
  # Every share of the company at the start of the inkomstår.
  total_shares_at_start: int
  # The grundbelopp is used for shares in one company only.
  uses_basic_amount: bool
  # Löneunderlag: cash pay in the year before the inkomstår.
  payroll_base: K10Figure
  # The owner's and närståendes own cash pay in the year before (the 50 times cap).
  own_pay: K10Figure
  # Omkostnadsbelopp of the shares held at the start of the year.
  cost_basis: K10Figure
  # Sparat utdelningsutrymme from the owner's K10 the year before.
  saved_dividend_space: K10Figure
  # Dividend the owner received in the inkomstår (betalningsdag in the year).
  dividend: K10Figure


type K10LineKey = Literal[
  "ownership_share",
  "basic_amount_company",
  "basic_amount",
  "payroll_base",
  "payroll_owner_share",
  "payroll_deduction",
  "wage_space_before_cap",
  "own_pay",
  "own_pay_cap",
  "wage_space",
  "cost_basis",
  "cost_basis_threshold",
  "interest_rate",
  "capital_interest",
  "annual_limit",
  "saved_space_brought_forward",
  "total_limit",
  "dividend",
  "dividend_within_limit",
  "dividend_capital_taxable",
  "dividend_service",
  "dividend_above_ceiling",
  "saved_space_carried_forward",
]
K10_LINE_KEYS: Final[tuple[K10LineKey, ...]] = get_args(K10LineKey.__value__)


class K10Line(TypedDict):
  key: K10LineKey
  label_sv: str
  # Kronor to the öre, or percent for ownership_share and interest_rate.
  amount: Decimal
  unit: Literal["sek", "percent"]
  source: K10FigureSource
  detail_sv: str


class K10Result(TypedDict):
  lines: list[K10Line]
  basic_amount: Decimal
  wage_space: Decimal
  capital_interest: Decimal
  annual_limit: Decimal
  total_limit: Decimal
  dividend: Decimal
  dividend_within_limit: Decimal
  dividend_service: Decimal
  dividend_above_ceiling: Decimal
  saved_space_carried_forward: Decimal


_ZERO: Final = Decimal(0)


def _kr(n: Number) -> str:
  return intl_decimal(n, maximum_fraction_digits=2).replace(chr(0xA0), " ")


def _at_least_zero(figure: K10Figure) -> Decimal:
  return round_ore(max(_ZERO, figure["amount"]))


def _line(key: K10LineKey, label_sv: str, amount: Decimal, source: K10FigureSource, detail_sv: str, unit: Literal["sek", "percent"] = "sek") -> K10Line:
  return {"key": key, "label_sv": label_sv, "amount": amount, "unit": unit, "source": source, "detail_sv": detail_sv}


def _given(key: K10LineKey, label_sv: str, amount: Decimal, figure: K10Figure) -> K10Line:
  return _line(key, label_sv, amount, figure["source"], figure["detail_sv"])


def compute_k10(input_: K10Input) -> K10Result:
  """The K10 underlag for one owner. Products and quotients are taken on doubles and rounded once, as Accounted took them."""
  p = input_["params"]
  year, prior = p.income_year, p.income_year - 1
  shares, total_shares = input_["shares_at_start"], input_["total_shares_at_start"]
  share = shares / total_shares if total_shares > 0 else 0.0
  share_pct = round_ore(share * 100)

  basic_company = BASIC_AMOUNT_IBB * p.ibb_prior_year
  basic = round_ore(to_double(basic_company) * share) if input_["uses_basic_amount"] else _ZERO

  payroll_base = _at_least_zero(input_["payroll_base"])
  payroll_owner_share = round_ore(to_double(payroll_base) * share)
  deduction = PAYROLL_DEDUCTION_IBB * p.ibb_prior_year
  before_cap = round_ore(max(0.0, to_double(PAYROLL_SHARE) * (to_double(payroll_owner_share) - to_double(deduction))))
  own_pay = _at_least_zero(input_["own_pay"])
  cap = round_ore(OWN_PAY_CAP_MULTIPLE * own_pay)
  wage_space = min(before_cap, cap)

  cost_basis = _at_least_zero(input_["cost_basis"])
  rate_pct = round_ore(p.slr_percent + INTEREST_MARGIN_PP)
  interest = round_ore(max(0.0, to_double(cost_basis) - to_double(COST_BASIS_THRESHOLD)) * (to_double(rate_pct) / 100))

  annual = round_ore(basic + wage_space + interest)
  saved = _at_least_zero(input_["saved_dividend_space"])
  total = round_ore(annual + saved)

  dividend = _at_least_zero(input_["dividend"])
  within = min(dividend, total)
  capital_taxable = round_ore(to_double(within) * 2 / 3)
  above = round_ore(dividend - within)
  ceiling = SERVICE_CEILING_IBB * p.ibb_income_year
  service = min(above, ceiling)
  above_ceiling = round_ore(above - service)
  carried = round_ore(max(_ZERO, total - dividend))

  return {
    "lines": [
      _line(
        "ownership_share",
        "Ägarandel vid årets ingång",
        share_pct,
        "register",
        f"{_kr(shares)} av {_kr(total_shares)} aktier enligt aktieboken {prior}-12-31",
        "percent",
      ),
      _line("basic_amount_company", "Grundbelopp för bolaget", basic_company, "rule", f"4 inkomstbasbelopp {prior} (4 x {_kr(p.ibb_prior_year)} kr)"),
      _line("basic_amount", "Grundbelopp för dina aktier", basic, "computed", "Grundbeloppet fördelat efter antal aktier")
      if input_["uses_basic_amount"]
      else _line("basic_amount", "Grundbelopp för dina aktier", basic, "owner", "Grundbeloppet används i ett annat bolag (ditt val)"),
      _given("payroll_base", f"Löneunderlag (kontant lön {prior})", payroll_base, input_["payroll_base"]),
      _line("payroll_owner_share", "Din andel av löneunderlaget", payroll_owner_share, "computed", f"Löneunderlaget x ägarandelen {_kr(share_pct)} %"),
      _line("payroll_deduction", "Avdrag 8 inkomstbasbelopp", deduction, "rule", f"8 x {_kr(p.ibb_prior_year)} kr (inkomstbasbelopp {prior})"),
      _line("wage_space_before_cap", "Lönebaserat utrymme före spärr", before_cap, "computed", "50 % av andelen över avdraget"),
      _given("own_pay", f"Egen kontant lön {prior} (du och närstående)", own_pay, input_["own_pay"]),
      _line("own_pay_cap", "Spärr: 50 gånger egen lön", cap, "computed", "50 x egen kontant lön"),
      _line("wage_space", "Lönebaserat utrymme", wage_space, "computed", "Det lägsta av utrymmet och spärren"),
      _given("cost_basis", "Omkostnadsbelopp vid årets ingång", cost_basis, input_["cost_basis"]),
      _line("cost_basis_threshold", "Avdrag från omkostnadsbeloppet", COST_BASIS_THRESHOLD, "rule", "Räntan beräknas på belopp över 100 000 kr"),
      _line("interest_rate", "Räntesats", rate_pct, "rule", f"Statslåneräntan 30 november {prior} ({_kr(p.slr_percent)} %) plus 9 procentenheter", "percent"),
      _line("capital_interest", "Ränta på omkostnadsbeloppet", interest, "computed", "(Omkostnadsbelopp - 100 000 kr) x räntesatsen"),
      _line("annual_limit", f"Årets gränsbelopp {year}", annual, "computed", "Grundbelopp + lönebaserat utrymme + ränta"),
      _given("saved_space_brought_forward", "Sparat utdelningsutrymme från föregående år", saved, input_["saved_dividend_space"]),
      _line("total_limit", "Gränsbelopp", total, "computed", "Årets gränsbelopp + sparat utdelningsutrymme (räknas inte upp)"),
      _given("dividend", f"Utdelning {year}", dividend, input_["dividend"]),
      _line("dividend_within_limit", "Utdelning inom gränsbeloppet", within, "computed", "Beskattas i inkomstslaget kapital"),
      _line("dividend_capital_taxable", "Skattepliktig del i kapital (2/3)", capital_taxable, "computed", "Två tredjedelar av utdelningen inom gränsbeloppet"),
      _line(
        "dividend_service",
        "Utdelning över gränsbeloppet, tjänst",
        service,
        "computed",
        f"Beskattas som tjänst, högst 90 inkomstbasbelopp {year} ({_kr(ceiling)} kr)",
      ),
      _line("dividend_above_ceiling", "Utdelning över takbeloppet, kapital", above_ceiling, "computed", "Beskattas i inkomstslaget kapital"),
      _line("saved_space_carried_forward", f"Sparat utdelningsutrymme till {year + 1}", carried, "computed", "Gränsbelopp - utdelning"),
    ],
    "basic_amount": basic,
    "wage_space": wage_space,
    "capital_interest": interest,
    "annual_limit": annual,
    "total_limit": total,
    "dividend": dividend,
    "dividend_within_limit": within,
    "dividend_service": service,
    "dividend_above_ceiling": above_ceiling,
    "saved_space_carried_forward": carried,
  }
