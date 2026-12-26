"""What the books of the simulated company must say, worked out from the generator's facts and Swedish rules alone
(tests/sim/answer-key.ts). Nothing here imports product code beyond the öre rounding, and that is the point: a report is
judged against arithmetic it had no part in, so a wrong report cannot agree with itself.

The key keeps its own small ledger in statement lines, not BAS accounts: the generator knows a sale of 1 000 kr at 25 %
owes 250 kr of moms, and it does not need to know which account the product books that on. Every event posts balanced
amounts, positive for debit.

Rules, each from the swedish-* skills:
  moms           rutor per ML; filed amounts drop the öre per ruta (SFL), the gap goes to öresutjämning inside
                 nettoomsättningen
  avgifter       31.42 % of gross, born 1959 or later, no cap; filed in whole kronor on the month's total underlag, the
                 öre to öresutjämning
  skatteavdrag   column 1 of the employee's table, by the gross of the month
  semester       procentregeln: 12 % of gross, plus avgifter on it
  avskrivning    linear from the day of purchase, whole kronor per year; an asset the register takes over with
                 depreciation already booked (redan avskrivet per a day) goes on linearly over what is left of its life
                 from the day after
  anläggningsnot per balance sheet post (ÅRL 5 kap. 8 §, K2 18.10): the opening and closing anskaffningsvärden and
                 avskrivningar are what the books hold, and årets avskrivningar what they booked in the year, whoever
                 booked it
  lagerförändring the counted value on balansdagen against the stock the books hold, the difference in the year's result
  bolagsskatt    20.6 % of the whole result before tax with non-deductible cost added back, the base floored to a whole
                 ten kronor; what the bokslut books is in that result like any other line
  representation meals give no income tax deduction; moms is deductible up to 300 kr per person, which these lunches stay
                 under
  särskild löneskatt 24,26 % of the year's tjänstepension premiums, whole kronor, booked at year end and paid with the
                 slutlig skatt; the premiums are the underlag on INK2 1.4
"""

import calendar
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Literal

from api.money import round_ore
from api.tests.sim.generate import (
  AnnualReport,
  Asset,
  BankFee,
  CardCost,
  CorporateTax,
  CorporateTaxPaid,
  CreditNote,
  Depreciation,
  DepreciationByHand,
  OpenFiscalYear,
  Payroll,
  PayrollTaxesPaid,
  PensionPremium,
  PensionTax,
  Purchase,
  PurchaseLine,
  PurchasePayment,
  SalaryChange,
  Sale,
  SalePayment,
  ShareCapital,
  SimEmployee,
  SimPlan,
  StockCount,
  VatPaid,
  VatRate,
  VatSettlement,
  YearEnd,
)

_AVGIFTER_RATE = Decimal("0.3142")
_VACATION_RATE = Decimal("0.12")
_CORPORATE_TAX_RATE = Decimal("0.206")
_PENSION_TAX_RATE = Decimal("0.2426")
# Moms the buyer accounts for itself on services from another EU country.
_REVERSE_CHARGE_RATE = 25
_ZERO = Decimal(0)

type TaxRow = tuple[int, int, int]
"""From, to (0: open-ended) and column 1 of a row of a monthly tax table."""

TAX_TABLES: dict[str, dict[str, dict[Literal["amount", "percent"], list[TaxRow]]]] = json.loads(
  (Path(__file__).parent / "fixtures/tax-tables.json").read_text(encoding="utf-8")
)
"""The official monthly tables (Skatteverket's open data, 2024-2026, tables 30 and 33, column 1), by year and table."""

type Line = Literal[
  # Income statement
  "revenue",
  "external_costs",
  "personnel_costs",
  "stock_change",
  "depreciation",
  "corporate_tax",
  # Assets
  "tangible_assets",
  "stock",
  "receivables",
  "cash",
  # Equity and liabilities
  "share_capital",
  "supplier_payables",
  "corporate_tax_liability",
  "pension_tax_liability",
  "vat_liability",
  "payroll_liabilities",
  "accrued_vacation",
]
type _Ledger = defaultdict[Line, Decimal]


@dataclass(slots=True)
class VatBoxes:
  ruta05: Decimal = _ZERO
  ruta10: Decimal = _ZERO
  ruta11: Decimal = _ZERO
  ruta12: Decimal = _ZERO
  ruta21: Decimal = _ZERO
  ruta30: Decimal = _ZERO
  ruta39: Decimal = _ZERO
  ruta40: Decimal = _ZERO
  ruta48: Decimal = _ZERO
  # To pay, exact to the öre.
  ruta49: Decimal = _ZERO
  # To pay as filed, whole kronor.
  filed_net: int = 0


type _Box = Literal["ruta05", "ruta10", "ruta11", "ruta12", "ruta21", "ruta30", "ruta39", "ruta40", "ruta48"]


@dataclass(frozen=True, slots=True)
class AgiEmployee:
  key: str
  gross: int
  tax: int
  avgifter: Decimal


@dataclass(frozen=True, slots=True)
class PayrollMonth:
  year: int
  month: int
  employees: list[AgiEmployee]
  total_gross: Decimal
  total_tax: Decimal
  # The cost, exact to the öre per employee.
  total_avgifter: Decimal
  # The declared amount, whole kronor: what the skattekonto is charged.
  filed_avgifter: int
  total_net: Decimal
  # Skatteavdrag plus filed avgifter.
  payable: Decimal


@dataclass(frozen=True, slots=True)
class YearFigures:
  year: int
  # Income statement, costs as positive amounts.
  revenue: Decimal
  external_costs: Decimal
  personnel_costs: Decimal
  # Lagerförändring: a stock that grew is a negative cost.
  stock_change: Decimal
  depreciation: Decimal
  result_before_tax: Decimal
  corporate_tax: int
  result: Decimal
  non_deductible_costs: Decimal
  tax_base: int
  # Tjänstepension premiums of the year: the underlag för särskild löneskatt (INK2 1.4).
  pension_costs: Decimal
  # Särskild löneskatt booked on them.
  pension_tax: int
  # Balance sheet at the last day of the year.
  tangible_assets: Decimal
  stock: Decimal
  receivables: Decimal
  cash: Decimal
  total_assets: Decimal
  share_capital: Decimal
  retained_earnings: Decimal
  supplier_payables: Decimal
  corporate_tax_liability: Decimal
  pension_tax_liability: Decimal
  vat_liability: Decimal
  payroll_liabilities: Decimal
  accrued_vacation: Decimal
  total_equity_and_liabilities: Decimal


@dataclass(frozen=True, slots=True)
class FixedAssetNoteKey:
  cost_opening: Decimal
  purchases: Decimal
  accumulated_opening: Decimal
  depreciation: Decimal


@dataclass(frozen=True, slots=True)
class AnswerKey:
  # Keyed '2024-Q1'.
  vat: dict[str, VatBoxes]
  # Keyed '2024-01', the payment month.
  payroll: dict[str, PayrollMonth]
  # The two closed years and the open one up to its last event.
  years: dict[int, YearFigures]
  # Bolagsskatt by income year.
  corporate_tax: dict[int, int]
  # Särskild löneskatt på pensionskostnader by income year.
  pension_tax: dict[int, int]
  # The Inventarier post of the anläggningsnot by year: every asset here is on 1220/1229.
  fixed_asset_note: dict[int, FixedAssetNoteKey]


def vat_key(year: int, quarter: int) -> str:
  return f"{year}-Q{quarter}"


def month_key(year: int, month: int) -> str:
  return f"{year}-{month:02d}"


def _vat_key_of(day: str) -> str:
  return vat_key(int(day[:4]), (int(day[5:7]) + 2) // 3)


_OUTPUT_BOX: dict[VatRate, _Box] = {25: "ruta10", 12: "ruta11", 6: "ruta12"}


def _sum(values: Iterable[Decimal | int]) -> Decimal:
  return round_ore(sum(values, _ZERO))


def _moms(net: Decimal | int, rate: int) -> Decimal:
  return round_ore(Decimal(net) * rate / 100)


def _whole_kronor(amount: Decimal | Fraction) -> int:
  """The nearest whole krona, 50 öre up."""
  return math.floor(Fraction(amount) + Fraction(1, 2))


def _taxable(result_before_tax: Decimal, non_deductible: Decimal) -> int:
  """The base of the bolagsskatt, floored to a whole ten kronor; a loss has none."""
  return int(max(_ZERO, result_before_tax + non_deductible) // 10) * 10


def monthly_tax(employee: SimEmployee, year: int, gross: int) -> int:
  rows = TAX_TABLES.get(str(year), {}).get(str(employee.tax_table), {}).get("amount", [])
  tax = next((column for start, end, column in rows if start <= gross <= end), None)
  if tax is None:
    raise ValueError(f"no tax table row for {gross} kr in {year}, table {employee.tax_table}")
  return tax


def payroll_for(plan: SimPlan, year: int, month: int) -> PayrollMonth:
  last_day = date(year, month, calendar.monthrange(year, month)[1]).isoformat()
  employees = [
    AgiEmployee(key=employee.key, gross=gross, tax=monthly_tax(employee, year, gross), avgifter=round_ore(gross * _AVGIFTER_RATE))
    for employee in plan.employees
    if employee.start <= last_day and (gross := employee.salary.get(year)) is not None
  ]
  total_gross = _sum(row.gross for row in employees)
  total_tax = _sum(row.tax for row in employees)
  filed_avgifter = int(round_ore(total_gross * _AVGIFTER_RATE))
  return PayrollMonth(
    year=year,
    month=month,
    employees=employees,
    total_gross=total_gross,
    total_tax=total_tax,
    total_avgifter=_sum(row.avgifter for row in employees),
    filed_avgifter=filed_avgifter,
    total_net=round_ore(total_gross - total_tax),
    payable=round_ore(total_tax + filed_avgifter),
  )


def _vacation_cost(plan: SimPlan, payroll: PayrollMonth) -> Decimal:
  """Earned vacation pay of the month with avgifter on it: the owner has none."""
  owners = {employee.key for employee in plan.employees if employee.owner}
  earned = [round_ore(row.gross * _VACATION_RATE) for row in payroll.employees if row.key not in owners]
  return _sum([*earned, *(round_ore(amount * _AVGIFTER_RATE) for amount in earned)])


def _days_between(from_inclusive: str, to_inclusive: str) -> int:
  return (date.fromisoformat(to_inclusive) - date.fromisoformat(from_inclusive)).days + 1


def _whole_months_between(start: str, end: str) -> int:
  """Whole months from one day to the same day of a later month (the sim only states such dates)."""
  if start[8:] != end[8:]:
    raise ValueError(f"the answer key counts whole months only: {start} to {end}")
  return (int(end[:4]) - int(start[:4])) * 12 + int(end[5:7]) - int(start[5:7])


def _add_months(day: str, months: int) -> str:
  total = int(day[:4]) * 12 + int(day[5:7]) - 1 + months
  return f"{total // 12}-{total % 12 + 1:02d}-{day[8:]}"


def depreciation_for(asset: Asset, year: int) -> int:
  """Linear over the useful life, from the day of purchase, whole kronor per year. Taken over with depreciation already
  booked: what is left of the cost, linearly over what is left of the life, from the day after the stated day."""
  year_start, year_end = f"{year}-01-01", f"{year}-12-31"
  start = asset.acquisition_date or asset.date
  annual = Fraction(asset.cost * 12, asset.useful_life_months)
  if asset.opening_amount and asset.opening_date:
    life_end = _add_months(start, asset.useful_life_months)
    start = (date.fromisoformat(asset.opening_date) + timedelta(days=1)).isoformat()
    annual = Fraction((asset.cost - asset.opening_amount) * 12, _whole_months_between(start, life_end))
  if start > year_end:
    return 0
  in_service = max(start, year_start)
  return _whole_kronor(annual * _days_between(in_service, year_end) / _days_between(year_start, year_end))


@dataclass(frozen=True, slots=True)
class _Totals:
  net: Decimal
  moms: Decimal
  gross: Decimal


def _totals(lines: Iterable[tuple[int, VatRate]]) -> _Totals:
  lines = list(lines)
  net = _sum(net for net, _ in lines)
  moms = _sum(_moms(net, rate) for net, rate in lines)
  return _Totals(net=net, moms=moms, gross=round_ore(net + moms))


def _sale_totals(sale: Sale) -> _Totals:
  return _totals((line.quantity * line.unit_price, line.vat_rate) for line in sale.lines)


def _purchase_totals(lines: Sequence[PurchaseLine]) -> _Totals:
  return _totals((line.net, line.vat_rate) for line in lines)


class _KeyBuilder:
  """Plays the events into the key's own ledger."""

  def __init__(self, plan: SimPlan) -> None:
    self.plan = plan
    self.ledger: _Ledger = defaultdict(Decimal)
    self.year_ledgers: dict[int, _Ledger] = {}
    self.vat: dict[str, VatBoxes] = {}
    self.payroll: dict[str, PayrollMonth] = {}
    self.years: dict[int, YearFigures] = {}
    self.corporate_tax: dict[int, int] = {}
    self.pension_tax: dict[int, int] = {}
    self.pension_premiums: defaultdict[int, Decimal] = defaultdict(Decimal)
    self.non_deductible: defaultdict[int, Decimal] = defaultdict(Decimal)
    self.asset_purchases: defaultdict[int, Decimal] = defaultdict(Decimal)
    self.sales: dict[str, Sale] = {}
    self.purchases: dict[str, Purchase] = {}
    self.assets: list[Asset] = []
    self.supplier_types = {supplier.key: supplier.type for supplier in plan.suppliers}
    self.customer_types = {customer.key: customer.type for customer in plan.customers}

  def build(self) -> AnswerKey:
    events = self.plan.events
    for index, event in enumerate(events):
      self._play(event)
      year = int(event.date[:4])
      if index + 1 == len(events) or int(events[index + 1].date[:4]) != year:
        self.years[year] = self._year_figures(year)
    return AnswerKey(
      vat=self.vat,
      payroll=self.payroll,
      years=self.years,
      corporate_tax=self.corporate_tax,
      pension_tax=self.pension_tax,
      fixed_asset_note=self._fixed_asset_note(),
    )

  def _post(self, day: str, what: str, amounts: dict[Line, Decimal]) -> None:
    balance = _sum(amounts.values())
    if balance != 0:
      raise ValueError(f"the answer key does not balance on {what}: {balance}")
    year_ledger = self.year_ledgers.setdefault(int(day[:4]), defaultdict(Decimal))
    for ledger in (self.ledger, year_ledger):
      for line, amount in amounts.items():
        ledger[line] = round_ore(ledger[line] + amount)

  def _add_box(self, day: str, box: _Box, amount: Decimal | int) -> None:
    row = self.vat.setdefault(_vat_key_of(day), VatBoxes())
    setattr(row, box, round_ore(getattr(row, box) + amount))

  def _book_sale(self, sale: Sale, day: str, sign: Literal[1, -1]) -> None:
    totals = _sale_totals(sale)
    self._post(day, sale.id, {"receivables": sign * totals.gross, "revenue": -sign * totals.net, "vat_liability": -sign * totals.moms})
    for line in sale.lines:
      net = line.quantity * line.unit_price
      if line.vat_rate != 0:
        self._add_box(day, "ruta05", sign * net)
        self._add_box(day, _OUTPUT_BOX[line.vat_rate], sign * _moms(net, line.vat_rate))
      else:
        self._add_box(day, "ruta39" if self.customer_types.get(sale.customer) == "eu_business" else "ruta40", sign * net)

  def _book_purchase(self, purchase: Purchase) -> None:
    day = purchase.date
    totals = _purchase_totals(purchase.lines)
    costs = _sum(line.net for line in purchase.lines if line.account != "1220")
    asset_cost = _sum(line.net for line in purchase.lines if line.account == "1220")
    self.asset_purchases[int(day[:4])] += asset_cost
    self._post(
      day, purchase.id, {"external_costs": costs, "tangible_assets": asset_cost, "vat_liability": totals.moms, "supplier_payables": -totals.gross}
    )
    self._add_box(day, "ruta48", totals.moms)
    if self.supplier_types.get(purchase.supplier) == "eu_business":
      reverse_moms = _moms(costs, _REVERSE_CHARGE_RATE)
      self._add_box(day, "ruta21", costs)
      self._add_box(day, "ruta30", reverse_moms)
      self._add_box(day, "ruta48", reverse_moms)

  def _book_payroll(self, event: Payroll) -> None:
    month = payroll_for(self.plan, event.year, event.month)
    self.payroll[month_key(event.year, event.month)] = month
    vacation = _vacation_cost(self.plan, month)
    self._post(
      event.date,
      f"payroll {event.year}-{event.month}",
      {
        "personnel_costs": round_ore(month.total_gross + month.total_avgifter + vacation),
        "cash": -month.total_net,
        "payroll_liabilities": -month.payable,
        "accrued_vacation": -vacation,
        "revenue": -round_ore(month.total_avgifter - month.filed_avgifter),
      },
    )

  def _close_vat_quarter(self, year: int, quarter: int) -> VatBoxes:
    row = self.vat.setdefault(vat_key(year, quarter), VatBoxes())
    output = (row.ruta10, row.ruta11, row.ruta12, row.ruta30)
    row.ruta49 = round_ore(_sum(output) - row.ruta48)
    row.filed_net = sum(int(amount) for amount in output) - int(row.ruta48)
    return row

  def _play(self, event: object) -> None:
    match event:
      case ShareCapital(date=day, amount=amount):
        self._post(day, event.type, {"cash": Decimal(amount), "share_capital": Decimal(-amount)})
      case Sale(date=day):
        self.sales[event.id] = event
        self._book_sale(event, day, 1)
      case SalePayment(date=day, sale_id=sale_id):
        gross = _sale_totals(self.sales[sale_id]).gross
        self._post(day, sale_id, {"cash": gross, "receivables": -gross})
      case CreditNote(date=day, sale_id=sale_id):
        self._book_sale(self.sales[sale_id], day, -1)
      case Purchase():
        self.purchases[event.id] = event
        self._book_purchase(event)
      case PurchasePayment(date=day, purchase_id=purchase_id):
        gross = _purchase_totals(self.purchases[purchase_id].lines).gross
        self._post(day, purchase_id, {"supplier_payables": gross, "cash": -gross})
      case Asset():
        self.assets.append(event)
      case DepreciationByHand(date=day, amount=amount):
        self._post(day, event.type, {"depreciation": Decimal(amount), "tangible_assets": Decimal(-amount)})
      case CardCost(date=day, net=net):
        totals = _totals([(net, event.vat_rate)])
        self._post(day, event.text, {"external_costs": Decimal(net), "vat_liability": totals.moms, "cash": -totals.gross})
        self._add_box(day, "ruta48", totals.moms)
        if event.category == "expense_representation":
          self.non_deductible[int(day[:4])] += net
      case BankFee(date=day, amount=amount):
        self._post(day, event.type, {"external_costs": Decimal(amount), "cash": Decimal(-amount)})
      case PensionPremium(date=day, amount=amount):
        self._post(day, event.type, {"personnel_costs": Decimal(amount), "cash": Decimal(-amount)})
        self.pension_premiums[int(day[:4])] += amount
      case PensionTax(date=day, year=year):
        tax = _whole_kronor(self.pension_premiums[year] * _PENSION_TAX_RATE)
        self.pension_tax[year] = tax
        self._post(day, event.type, {"personnel_costs": Decimal(tax), "pension_tax_liability": Decimal(-tax)})
      case Payroll():
        self._book_payroll(event)
      case PayrollTaxesPaid(date=day):
        payable = self.payroll[month_key(event.year, event.month)].payable
        self._post(day, event.type, {"payroll_liabilities": payable, "cash": -payable})
      case VatSettlement(date=day):
        row = self._close_vat_quarter(event.year, event.quarter)
        # Öretal fall away when filed; the difference is the company's to keep or bear.
        gap = round_ore(row.ruta49 - row.filed_net)
        self._post(day, event.type, {"vat_liability": gap, "revenue": -gap})
      case VatPaid(date=day):
        filed_net = Decimal(self.vat[vat_key(event.year, event.quarter)].filed_net)
        self._post(day, event.type, {"vat_liability": filed_net, "cash": -filed_net})
      case StockCount(date=day, value=value):
        change = round_ore(value - self.ledger["stock"])
        self._post(day, event.type, {"stock": change, "stock_change": -change})
      case Depreciation(date=day, year=year):
        written_off = Decimal(sum(depreciation_for(asset, year) for asset in self.assets))
        self._post(day, event.type, {"depreciation": written_off, "tangible_assets": -written_off})
      case CorporateTax(date=day, year=year):
        tax = _whole_kronor(_taxable(self._result_before_tax(year), self.non_deductible[year]) * _CORPORATE_TAX_RATE)
        self.corporate_tax[year] = tax
        self._post(day, event.type, {"corporate_tax": Decimal(tax), "corporate_tax_liability": Decimal(-tax)})
      case CorporateTaxPaid(date=day, year=year):
        # The slutskattebesked charges the särskild löneskatt with the bolagsskatt.
        tax, pension = self.corporate_tax[year], self.pension_tax.get(year, 0)
        self._post(
          day, event.type, {"corporate_tax_liability": Decimal(tax), "pension_tax_liability": Decimal(pension), "cash": Decimal(-(tax + pension))}
        )
      case OpenFiscalYear() | SalaryChange() | YearEnd() | AnnualReport():
        pass
      case _:
        raise TypeError(f"no such event: {event!r}")

  def _result_before_tax(self, year: int) -> Decimal:
    income = self.year_ledgers.get(year) or defaultdict(Decimal)
    costs = income["external_costs"] + income["personnel_costs"] + income["stock_change"] + income["depreciation"]
    return round_ore(-income["revenue"] - costs)

  def _year_figures(self, year: int) -> YearFigures:
    held = self.ledger
    income = self.year_ledgers.get(year) or defaultdict(Decimal)
    result_before_tax = self._result_before_tax(year)
    corporate_tax = self.corporate_tax.get(year, 0)
    result = round_ore(result_before_tax - corporate_tax)
    before = self.years.get(year - 1)
    retained_earnings = round_ore(before.retained_earnings + before.result) if before else _ZERO
    equity_and_liabilities: tuple[Line, ...] = (
      "share_capital",
      "supplier_payables",
      "corporate_tax_liability",
      "pension_tax_liability",
      "vat_liability",
      "payroll_liabilities",
      "accrued_vacation",
    )
    return YearFigures(
      year=year,
      revenue=-income["revenue"],
      external_costs=income["external_costs"],
      personnel_costs=income["personnel_costs"],
      stock_change=income["stock_change"],
      depreciation=income["depreciation"],
      result_before_tax=result_before_tax,
      corporate_tax=corporate_tax,
      result=result,
      non_deductible_costs=self.non_deductible[year],
      tax_base=_taxable(result_before_tax, self.non_deductible[year]),
      pension_costs=self.pension_premiums[year],
      pension_tax=self.pension_tax.get(year, 0),
      tangible_assets=held["tangible_assets"],
      stock=held["stock"],
      receivables=held["receivables"],
      cash=held["cash"],
      total_assets=_sum([held["tangible_assets"], held["stock"], held["receivables"], held["cash"]]),
      share_capital=-held["share_capital"],
      retained_earnings=retained_earnings,
      supplier_payables=-held["supplier_payables"],
      corporate_tax_liability=-held["corporate_tax_liability"],
      pension_tax_liability=-held["pension_tax_liability"],
      vat_liability=-held["vat_liability"],
      payroll_liabilities=-held["payroll_liabilities"],
      accrued_vacation=-held["accrued_vacation"],
      total_equity_and_liabilities=_sum([retained_earnings, result, *(-held[line] for line in equity_and_liabilities)]),
    )

  def _fixed_asset_note(self) -> dict[int, FixedAssetNoteKey]:
    note: dict[int, FixedAssetNoteKey] = {}
    cost_opening = accumulated_opening = _ZERO
    for year in sorted(self.years):
      purchases = self.asset_purchases[year]
      depreciation = self.year_ledgers[year]["depreciation"] if year in self.year_ledgers else _ZERO
      note[year] = FixedAssetNoteKey(
        cost_opening=cost_opening, purchases=purchases, accumulated_opening=accumulated_opening, depreciation=depreciation
      )
      cost_opening = round_ore(cost_opening + purchases)
      accumulated_opening = round_ore(accumulated_opening + depreciation)
    return note


def compute_answer_key(plan: SimPlan) -> AnswerKey:
  return _KeyBuilder(plan).build()
