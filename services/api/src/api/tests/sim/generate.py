"""The simulated company as facts: who it sells to, what it buys, who it pays and when, for 33 months from its first
day (tests/sim/generate.ts). Pure: the same seed and scale give the same company, and nothing here knows how the product
books anything.

Amounts are whole kronor before moms, so moms at 25, 12 and 6 % stays exact to the öre and every rounding in the books is
the product's own. The pseudo-random sequence is Accounted's, so a seed names the same company in both.
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

type SimScaleName = Literal["small", "full"]
type VatRate = Literal[25, 12, 6, 0]


@dataclass(frozen=True, slots=True)
class SimScale:
  swedish_customers: int
  sales_per_month: int
  hours_per_sale: tuple[int, int]
  card_costs_per_month: int
  extra_employees: int


SCALES: dict[SimScaleName, SimScale] = {
  "small": SimScale(swedish_customers=8, sales_per_month=6, hours_per_sale=(4, 80), card_costs_per_month=2, extra_employees=0),
  "full": SimScale(swedish_customers=60, sales_per_month=70, hours_per_sale=(2, 16), card_costs_per_month=25, extra_employees=5),
}


@dataclass(frozen=True, slots=True)
class SimCompany:
  name: str = "Simulerat Konsult AB"
  org_number: str = "556677-8899"
  bankgiro: str = "991-2346"
  address_line1: str = "Simuleringsgatan 1"
  postal_code: str = "11122"
  city: str = "Stockholm"
  contact_name: str = "Sara Simulant"
  contact_email: str = "ekonomi@simulerat-konsult.example"
  contact_phone: str = "08-1234567"
  share_capital: int = 50_000
  first_day: str = "2024-01-02"
  last_day: str = "2026-09-30"
  closed_years: tuple[int, ...] = (2024, 2025)
  open_year: int = 2026


SIM_COMPANY = SimCompany()


@dataclass(frozen=True, slots=True)
class SimCustomer:
  key: str
  name: str
  type: Literal["swedish_business", "eu_business", "non_eu_business"]
  country: str
  vat_number: str | None = None


@dataclass(frozen=True, slots=True)
class SimSupplier:
  key: str
  name: str
  type: Literal["swedish_business", "eu_business"]
  country: str
  vat_number: str | None = None


@dataclass(frozen=True, slots=True)
class SimEmployee:
  key: str
  first_name: str
  last_name: str
  personnummer: str
  owner: bool
  start: str
  # Column 1 of this Skatteverket table.
  tax_table: Literal[30, 33]
  # Gross per month, by year, from the month the person started.
  salary: dict[int, int]


@dataclass(frozen=True, slots=True)
class SaleLine:
  description: str
  quantity: int
  unit: str
  unit_price: int
  vat_rate: VatRate


@dataclass(frozen=True, slots=True)
class PurchaseLine:
  description: str
  account: str
  net: int
  vat_rate: VatRate


@dataclass(frozen=True, slots=True)
class ShareCapital:
  date: str
  amount: int
  type: Literal["share_capital"] = "share_capital"


@dataclass(frozen=True, slots=True)
class OpenFiscalYear:
  date: str
  year: int
  type: Literal["open_fiscal_year"] = "open_fiscal_year"


@dataclass(frozen=True, slots=True)
class Sale:
  date: str
  id: str
  customer: str
  due_date: str
  lines: tuple[SaleLine, ...]
  type: Literal["sale"] = "sale"


@dataclass(frozen=True, slots=True)
class SalePayment:
  date: str
  sale_id: str
  via_bank_row: bool
  type: Literal["sale_payment"] = "sale_payment"


@dataclass(frozen=True, slots=True)
class CreditNote:
  date: str
  sale_id: str
  type: Literal["credit_note"] = "credit_note"


@dataclass(frozen=True, slots=True)
class Purchase:
  date: str
  id: str
  supplier: str
  number: str
  due_date: str
  lines: tuple[PurchaseLine, ...]
  type: Literal["purchase"] = "purchase"


@dataclass(frozen=True, slots=True)
class PurchasePayment:
  date: str
  purchase_id: str
  type: Literal["purchase_payment"] = "purchase_payment"


@dataclass(frozen=True, slots=True)
class Asset:
  date: str
  id: str
  purchase_id: str
  name: str
  cost: int
  useful_life_months: int
  # Bought before it went into the register: the purchase day. None: the event's day.
  acquisition_date: str | None = None
  # Depreciation already booked before the register took it over, per opening_date (inclusive).
  opening_amount: int | None = None
  opening_date: str | None = None
  type: Literal["asset"] = "asset"


@dataclass(frozen=True, slots=True)
class DepreciationByHand:
  date: str
  asset_name: str
  amount: int
  type: Literal["depreciation_by_hand"] = "depreciation_by_hand"


@dataclass(frozen=True, slots=True)
class CardCost:
  date: str
  category: str
  net: int
  vat_rate: VatRate
  text: str
  account: str | None = None
  type: Literal["card_cost"] = "card_cost"


@dataclass(frozen=True, slots=True)
class BankFee:
  date: str
  amount: int
  type: Literal["bank_fee"] = "bank_fee"


@dataclass(frozen=True, slots=True)
class PensionPremium:
  date: str
  amount: int
  type: Literal["pension_premium"] = "pension_premium"


@dataclass(frozen=True, slots=True)
class PensionTax:
  date: str
  year: int
  type: Literal["pension_tax"] = "pension_tax"


@dataclass(frozen=True, slots=True)
class SalaryChange:
  date: str
  employee: str
  monthly_salary: int
  type: Literal["salary_change"] = "salary_change"


@dataclass(frozen=True, slots=True)
class Payroll:
  date: str
  year: int
  month: int
  type: Literal["payroll"] = "payroll"


@dataclass(frozen=True, slots=True)
class PayrollTaxesPaid:
  date: str
  year: int
  month: int
  type: Literal["payroll_taxes_paid"] = "payroll_taxes_paid"


@dataclass(frozen=True, slots=True)
class VatSettlement:
  date: str
  year: int
  quarter: int
  type: Literal["vat_settlement"] = "vat_settlement"


@dataclass(frozen=True, slots=True)
class VatPaid:
  date: str
  year: int
  quarter: int
  type: Literal["vat_paid"] = "vat_paid"


@dataclass(frozen=True, slots=True)
class StockCount:
  date: str
  year: int
  value: int
  type: Literal["stock_count"] = "stock_count"


@dataclass(frozen=True, slots=True)
class Depreciation:
  date: str
  year: int
  type: Literal["depreciation"] = "depreciation"


@dataclass(frozen=True, slots=True)
class CorporateTax:
  date: str
  year: int
  type: Literal["corporate_tax"] = "corporate_tax"


@dataclass(frozen=True, slots=True)
class YearEnd:
  date: str
  year: int
  type: Literal["year_end"] = "year_end"


@dataclass(frozen=True, slots=True)
class AnnualReport:
  date: str
  year: int
  type: Literal["annual_report"] = "annual_report"


@dataclass(frozen=True, slots=True)
class CorporateTaxPaid:
  date: str
  year: int
  type: Literal["corporate_tax_paid"] = "corporate_tax_paid"


type SimEvent = (
  ShareCapital
  | OpenFiscalYear
  | Sale
  | SalePayment
  | CreditNote
  | Purchase
  | PurchasePayment
  | Asset
  | DepreciationByHand
  | CardCost
  | BankFee
  | PensionPremium
  | PensionTax
  | SalaryChange
  | Payroll
  | PayrollTaxesPaid
  | VatSettlement
  | VatPaid
  | StockCount
  | Depreciation
  | CorporateTax
  | YearEnd
  | AnnualReport
  | CorporateTaxPaid
)


@dataclass(frozen=True, slots=True)
class SimPlan:
  seed: int
  scale: SimScaleName
  customers: list[SimCustomer]
  suppliers: list[SimSupplier]
  employees: list[SimEmployee]
  events: list[SimEvent]


_U32 = 0xFFFFFFFF


class _Random:
  """mulberry32: small, seedable, and the same on every machine. Each draw is a uint32 k standing for k / 2^32."""

  def __init__(self, seed: int) -> None:
    self._state = seed & _U32

  def _next(self) -> int:
    self._state = (self._state + 0x6D2B79F5) & _U32
    t = self._state
    t = ((t ^ (t >> 15)) * (t | 1)) & _U32
    t ^= (t + (t ^ (t >> 7)) * (t | 61)) & _U32
    return t ^ (t >> 14)

  def between(self, minimum: int, maximum: int) -> int:
    """An integer from minimum to maximum, both included."""
    return minimum + (self._next() * (maximum - minimum + 1) >> 32)

  def chance(self, probability: float) -> bool:
    return self._next() / 2**32 < probability

  def pick[T](self, items: Sequence[T]) -> T:
    return items[self._next() * len(items) >> 32]


def _iso(year: int, month: int, day: int) -> str:
  return f"{year}-{month:02d}-{day:02d}"


def _add_days(day: str, days: int) -> str:
  return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def _last_day_of_month(year: int, month: int) -> int:
  return calendar.monthrange(year, month)[1]


def _weekday(day: str) -> str:
  """The day itself, or the Monday after a weekend: nothing here is paid on a Sunday."""
  return _add_days(day, {5: 2, 6: 1}.get(date.fromisoformat(day).weekday(), 0))


def _samordningsnummer(year: int, month: int, day: int, serial: int) -> str:
  """Fabricated: the +60 day marks a samordningsnummer, and none here belongs to anyone."""
  body = f"{year % 100:02d}{month:02d}{day + 60}{serial:03d}"
  doubled = [int(digit) * (2 if index % 2 == 0 else 1) for index, digit in enumerate(body)]
  total = sum(digit - 9 if digit > 9 else digit for digit in doubled)
  return f"{year}{body[2:]}{(10 - total % 10) % 10}"


_PREFIXES = ("Nordljus", "Fjällgård", "Östersund", "Granhed", "Solvik", "Björkdal", "Havsbris", "Ljungvik", "Stenbro", "Älvsby")
_TRADES = ("Bygg", "Data", "Logistik", "Media", "Fastigheter", "Energi", "Hälsa", "Handel")


def _build_customers(count: int) -> list[SimCustomer]:
  swedish = [
    SimCustomer(
      key=f"customer-{index + 1}",
      name=f"{_PREFIXES[index % len(_PREFIXES)]} {_TRADES[index % len(_TRADES)]} {index // 40 + 1} AB",
      type="swedish_business",
      country="SE",
    )
    for index in range(count)
  ]
  return [
    *swedish,
    SimCustomer(key="eu-de", name="Simuliert Beratung GmbH", type="eu_business", country="DE", vat_number="DE999999999"),
    SimCustomer(key="eu-fi", name="Simuloitu Palvelu Oy", type="eu_business", country="FI", vat_number="FI99999999"),
    SimCustomer(key="export-no", name="Simulert Radgivning AS", type="non_eu_business", country="NO"),
  ]


_SUPPLIERS = (
  SimSupplier(key="landlord", name="Simulerade Lokaler AB", type="swedish_business", country="SE"),
  SimSupplier(key="telecom", name="Simulerad Telekom AB", type="swedish_business", country="SE"),
  SimSupplier(key="software", name="Simulerad Programvara AB", type="swedish_business", country="SE"),
  SimSupplier(key="accountant", name="Simulerad Redovisning AB", type="swedish_business", country="SE"),
  SimSupplier(key="insurance", name="Simulerad Försäkring AB", type="swedish_business", country="SE"),
  SimSupplier(key="hotel", name="Simulerat Hotell AB", type="swedish_business", country="SE"),
  SimSupplier(key="rail", name="Simulerade Tåg AB", type="swedish_business", country="SE"),
  SimSupplier(key="hardware", name="Simulerad Hårdvara AB", type="swedish_business", country="SE"),
  SimSupplier(key="cloud-ie", name="Simulated Cloud Ltd", type="eu_business", country="IE", vat_number="IE9999999WA"),
)


def _build_employees(extra: int) -> list[SimEmployee]:
  people = [
    SimEmployee(
      key="owner",
      first_name="Sara",
      last_name="Simulant",
      personnummer=_samordningsnummer(1980, 3, 14, 11),
      owner=True,
      start="2024-01-01",
      tax_table=30,
      salary={2024: 42_000, 2025: 45_000, 2026: 48_000},
    ),
    SimEmployee(
      key="consultant-1",
      first_name="Erik",
      last_name="Exempel",
      personnummer=_samordningsnummer(1988, 7, 2, 23),
      owner=False,
      start="2024-02-01",
      tax_table=30,
      salary={2024: 38_000, 2025: 39_500, 2026: 41_000},
    ),
    SimEmployee(
      key="consultant-2",
      first_name="Lina",
      last_name="Lindtest",
      personnummer=_samordningsnummer(1992, 11, 21, 34),
      owner=False,
      start="2024-09-01",
      tax_table=33,
      salary={2024: 36_000, 2025: 37_000, 2026: 38_500},
    ),
  ]
  people += [
    SimEmployee(
      key=f"consultant-{index + 3}",
      first_name=f"Anställd{index + 3}",
      last_name="Simulant",
      personnummer=_samordningsnummer(1985 + index, 1 + index, 5 + index, 45 + index),
      owner=False,
      start=_iso(2025, 1 + index, 1),
      tax_table=30 if index % 2 == 0 else 33,
      salary={2025: 35_000 + index * 1_000, 2026: 36_000 + index * 1_000},
    )
    for index in range(extra)
  ]
  return people


def _build_sale(random: _Random, index: int, day: str, customer: SimCustomer, hours: int) -> list[SimEvent]:
  """The sale, and its payment or its credit note."""
  id_ = f"sale-{index}"
  rate = random.pick((950, 1050, 1150, 1250, 1375)) + random.between(0, 95)
  domestic = customer.type == "swedish_business"
  lines = [SaleLine("Konsulttimmar", hours, "tim", rate, 25 if domestic else 0)]
  if domestic and random.chance(0.15):
    lines.append(SaleLine("Kurslitteratur, e-bok", random.between(1, 12), "st", 249, 6))
  if domestic and random.chance(0.1):
    lines.append(SaleLine("Lunch vid kursdag", random.between(4, 16), "st", 135, 12))
  sale = Sale(date=day, id=id_, customer=customer.key, due_date=_add_days(day, 30), lines=tuple(lines))

  # One sale in 25 is credited in full; the rest are paid, a little late or early.
  if random.chance(0.04):
    return [sale, CreditNote(date=_weekday(_add_days(day, random.between(3, 20))), sale_id=id_)]
  paid = _weekday(_add_days(day, random.between(18, 44)))
  return [sale, SalePayment(date=paid, sale_id=id_, via_bank_row=index % 4 == 0)]


# The monthly tjänstepension premium for the owner, whole kronor.
_PENSION_PREMIUM = 2_500

# The handelsvaror the signed list counts on each balansdag: a stock count books the change, as year_end.
_STOCK_VALUE = {2024: 40_000, 2025: 25_000}

# (category, account, vat rate, text, min, max)
_CARD_COSTS: tuple[tuple[str, str, VatRate, str, int, int], ...] = (
  ("expense_office", "6110", 25, "Kontorsmaterial", 180, 1_900),
  ("expense_software", "6540", 25, "Mjukvaruprenumeration", 90, 900),
  ("expense_marketing", "5910", 25, "Annonsering", 400, 4_800),
)

# Assets bought over the years, (date, name, cost): the supplier invoice books them, the register depreciates them over
# five years.
_ASSET_PURCHASES = (
  ("2024-02-12", "Bärbara datorer", 60_000),
  ("2024-09-16", "Kontorsmöbler", 48_000),
  ("2025-05-12", "Skärmar och dockor", 36_000),
  ("2026-03-16", "Bärbara datorer, utbyte", 45_000),
)


class _Purchases:
  """The supplier invoices, numbered in the order they are generated."""

  def __init__(self) -> None:
    self._count = 0

  def add(self, supplier: str, day: str, lines: tuple[PurchaseLine, ...], paid_after_days: int = 25) -> tuple[Purchase, PurchasePayment]:
    self._count += 1
    purchase = Purchase(
      date=day,
      id=f"purchase-{self._count}",
      supplier=supplier,
      number=f"{supplier[:3].upper()}-{self._count}",
      due_date=_add_days(day, 30),
      lines=lines,
    )
    return purchase, PurchasePayment(date=_weekday(_add_days(day, paid_after_days)), purchase_id=purchase.id)


def _monthly_purchases(random: _Random, year: int, month: int, purchases: _Purchases) -> list[SimEvent]:
  events: list[SimEvent] = []

  def add(supplier: str, day: int, line: PurchaseLine, paid_after_days: int = 25) -> None:
    events.extend(purchases.add(supplier, _iso(year, month, day), (line,), paid_after_days))

  add("landlord", 1, PurchaseLine("Lokalhyra", "5010", 14_000 + (year - 2024) * 600, 25), 3)
  add("telecom", 4, PurchaseLine("Telefoni och bredband", "6212", random.between(1_400, 1_900), 25))
  add("software", 6, PurchaseLine("Affärssystem och licenser", "6540", random.between(2_200, 3_400), 25))
  add("cloud-ie", 9, PurchaseLine("Molntjänster", "6540", random.between(1_500, 4_200), 0))
  add("hotel", 14, PurchaseLine("Hotell vid kundbesök", "5831", random.between(900, 4_200), 12))
  add("rail", 15, PurchaseLine("Tågresor", "5810", random.between(500, 2_400), 6))
  if month % 3 == 0:
    add("accountant", 20, PurchaseLine("Redovisningstjänster", "6530", random.between(5_500, 8_500), 25))
  if month == 1:
    add("insurance", 10, PurchaseLine("Företagsförsäkring", "6310", 9_600 + (year - 2024) * 400, 0))
  return events


def _asset_purchases(purchases: _Purchases) -> list[SimEvent]:
  events: list[SimEvent] = []
  for day, name, cost in _ASSET_PURCHASES:
    purchase, payment = purchases.add("hardware", day, (PurchaseLine(name, "1220", cost, 25),), 21)
    events += [purchase, payment, Asset(date=day, id=f"asset-{purchase.id}", purchase_id=purchase.id, name=name, cost=cost, useful_life_months=60)]
  return events


def _asset_depreciated_by_hand(purchases: _Purchases) -> list[SimEvent]:
  """Bought in December 2024 and taken into use in January, depreciated by hand a verifikat a month from then, and taken
  into the register on 2025-07-01 with what was depreciated stated per 2025-06-30: the note must open 2025 with what the
  books held then (none of it) and show the half year by hand among the year's avskrivningar."""
  bought, name, cost, useful_life_months, monthly = "2024-12-01", "Kaffemaskin och köksutrustning", 36_000, 36, 1_000
  purchase, payment = purchases.add("hardware", bought, (PurchaseLine(name, "1220", cost, 25),), 21)
  by_hand = [DepreciationByHand(date=_iso(2025, month, _last_day_of_month(2025, month)), asset_name=name, amount=monthly) for month in range(1, 7)]
  return [
    purchase,
    payment,
    *by_hand,
    Asset(
      date="2025-07-01",
      id=f"asset-{purchase.id}",
      purchase_id=purchase.id,
      name=name,
      cost=cost,
      useful_life_months=useful_life_months,
      acquisition_date=bought,
      opening_amount=monthly * len(by_hand),
      opening_date="2025-06-30",
    ),
  ]


def _month_events(random: _Random, scale: SimScale, year: int, month: int, purchases: _Purchases) -> list[SimEvent]:
  """What a month holds beside its sales."""
  events = _monthly_purchases(random, year, month, purchases)
  for _ in range(scale.card_costs_per_month):
    category, account, vat_rate, text, minimum, maximum = random.pick(_CARD_COSTS)
    day = _weekday(_iso(year, month, random.between(2, 27)))
    events.append(CardCost(date=day, category=category, account=account, net=random.between(minimum, maximum), vat_rate=vat_rate, text=text))
  if month % 3 == 2:
    # Meal representation: no income tax deduction, moms on the part within 300 kr per person.
    text = "Kundlunch, fyra personer, kundmöte om ramavtal"
    events.append(CardCost(date=_weekday(_iso(year, month, 18)), category="expense_representation", net=1_000, vat_rate=12, text=text))
  last_day = _iso(year, month, _last_day_of_month(year, month))
  events.append(BankFee(date=_weekday(last_day), amount=245))
  # The owner's tjänstepension: a premium to the insurer, no moms, särskild löneskatt at year end.
  events.append(PensionPremium(date=_weekday(_iso(year, month, 20)), amount=_PENSION_PREMIUM))

  events.append(Payroll(date=_weekday(_iso(year, month, 25)), year=year, month=month))
  # AGI and payment fall on the 12th, the 17th in January and August.
  tax_day = _iso(year + 1, 1, 17) if month == 12 else _iso(year, month + 1, 17 if month == 7 else 12)
  if tax_day <= SIM_COMPANY.last_day:
    events.append(PayrollTaxesPaid(date=_weekday(tax_day), year=year, month=month))

  if month % 3 == 0:
    quarter = month // 3
    events.append(VatSettlement(date=last_day, year=year, quarter=quarter))
    due = _iso(year + 1, 2, 12) if month == 12 else _iso(year, month + 2, 17 if month == 6 else 12)
    if due <= SIM_COMPANY.last_day:
      events.append(VatPaid(date=_weekday(due), year=year, quarter=quarter))
  return events


def _year_end_events(year: int) -> list[SimEvent]:
  last_day = _iso(year, 12, 31)
  events: list[SimEvent] = [
    StockCount(date=last_day, year=year, value=_STOCK_VALUE[year]),
    Depreciation(date=last_day, year=year),
    PensionTax(date=last_day, year=year),
    CorporateTax(date=last_day, year=year),
    YearEnd(date=_iso(year + 1, 3, 20), year=year),
    AnnualReport(date=_iso(year + 1, 5, 20), year=year),
  ]
  # Slutlig skatt falls due in the November after the tax return.
  tax_paid = _iso(year + 1, 11, 12)
  if tax_paid <= SIM_COMPANY.last_day:
    events.append(CorporateTaxPaid(date=_weekday(tax_paid), year=year))
  return events


def generate_company(seed: int, scale_name: SimScaleName) -> SimPlan:
  random = _Random(seed)
  scale = SCALES[scale_name]
  customers = _build_customers(scale.swedish_customers)
  employees = _build_employees(scale.extra_employees)
  swedish_customers = [customer for customer in customers if customer.type == "swedish_business"]
  foreign_customers = [customer for customer in customers if customer.type != "swedish_business"]
  purchases = _Purchases()
  sale_index = 0

  events: list[SimEvent] = [ShareCapital(date=SIM_COMPANY.first_day, amount=SIM_COMPANY.share_capital)]
  events += _asset_purchases(purchases)
  events += _asset_depreciated_by_hand(purchases)

  for year in range(2024, 2027):
    if year > 2024:
      events.append(OpenFiscalYear(date=_iso(year - 1, 12, 15), year=year))
      for employee in employees:
        if year in employee.salary and not employee.start.startswith(f"{year}-"):
          events.append(SalaryChange(date=_iso(year, 1, 2), employee=employee.key, monthly_salary=employee.salary[year]))
    for month in range(1, 10 if year == 2026 else 13):
      # July is quiet, as it is for every Swedish consultancy.
      for _ in range(-(-scale.sales_per_month // 3) if month == 7 else scale.sales_per_month):
        sale_index += 1
        customer = random.pick(foreign_customers if random.chance(0.08) else swedish_customers)
        day = random.between(1, _last_day_of_month(year, month))
        sale_date = _weekday(_iso(year, month, min(day, 26)))
        hours = random.between(*scale.hours_per_sale)
        events += _build_sale(random, sale_index, sale_date, customer, hours)
      events += _month_events(random, scale, year, month, purchases)
    if year != 2026:
      events += _year_end_events(year)

  # What falls after the last day stays open: a company never ends with nothing unpaid.
  ordered = sorted((event for event in events if event.date <= SIM_COMPANY.last_day), key=lambda event: event.date)
  return SimPlan(seed=seed, scale=scale_name, customers=customers, suppliers=list(_SUPPLIERS), employees=employees, events=ordered)
