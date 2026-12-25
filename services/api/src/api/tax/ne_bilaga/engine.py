"""NE-bilaga declaration engine (enskild näringsidkare). Port of src/lib/reports/ne-bilaga/ne-engine.ts.

BAS account balances to rutor R1-R11 and the balansräkning B1-B16 (NE_BALANCE_RANGES below).

Source: BAS kopplingstabell "NE - Inkomst av näringsverksamhet, Enskilda näringsidkare - övriga"
(NE_EJ_K1-Intervall-231002.xlsx, konton i BAS 2023, bas.se/kontoplaner/sru/), the table for a firm that keeps the full BAS
chart rather than the förenklat årsbokslut one. A test pins every BAS 2026 class 3-8 account (899x aside) to exactly one range.

R11 is the arithmetic of the form, R1+R2+R3+R4 - R5..R10, and must equal the booked result (BAS: 899x). The engine computes both
from the same trial balance; an account no range covers is named in a warning and the SRU file is refused, rather than leaving
it out of every ruta. A booked periodiseringsfond (881x) or skatt (89xx) refuses it too: an enskild firma claims the first only
on the NE-bilaga, and the second is the owner's private tax. Each ruta is in whole kronor, öre truncated toward zero (SFL 22
kap. 1 §), as on INK2.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import format_currency
from api.common.invariants.account_number import is_account_number
from api.companies.entity_type import files_income_return, is_entity_type
from api.companies.org_number import company_identity_from
from api.money import round_ore
from api.reports import service as reports
from api.tax.declaration_repository import DeclarationRepository
from api.tax.ink2.balances import amount_of, closing_net_debit, whole_kronor
from api.tax.ne_bilaga.types import (
  NE_ASSET_RUTOR,
  NE_COST_RUTOR,
  NE_LIABILITY_RUTOR,
  NE_REVENUE_RUTOR,
  NEAccountRange,
  NEBalansRuta,
  NEBreakdownPost,
  NEDeclaration,
  NERuta,
  NESida2Item,
)

_ONE_ORE = Decimal("0.01")


class NEDeclarationError(Exception):
  """The period or the company cannot have an NE declaration."""


def _line(start: str, end: str, ruta: NERuta) -> NEAccountRange:
  """A range whose balance goes to one ruta whatever its sign."""
  return NEAccountRange(start, end, ruta, ruta)


def _signed(start: str, end: str) -> NEAccountRange:
  """BAS (+)/(-): a credit balance is a ränteintäkt (R4), a debit balance a räntekostnad (R8)."""
  return NEAccountRange(start, end, "R4", "R8")


# Disjoint, sorted ranges: an account is in at most one, so order does not matter. BAS lists 30xx-37xx and 39xx on both R1 and R2
# ("the ruta follows what is booked on the account"): the split below follows the account's VAT status, R1 for momspliktig
# (export, VMB and omvänd moms included) and R2 for momsfri, with 3100 and 39xx on R2 unless the account says momspliktig. R3
# (bil- och bostadsförmån) has no BAS account.
NE_ACCOUNT_RANGES: tuple[NEAccountRange, ...] = (
  _line("3000", "3003", "R1"),
  _line("3004", "3004", "R2"),  # Försäljning inom Sverige, momsfri
  _line("3005", "3099", "R1"),
  _line("3100", "3100", "R2"),
  _line("3101", "3403", "R1"),
  _line("3404", "3404", "R2"),  # Egna uttag, momsfria
  _line("3405", "3799", "R1"),
  _line("3800", "3899", "R4"),  # 38xx
  _line("3900", "3912", "R2"),
  _line("3913", "3914", "R1"),  # Frivilligt och övriga momspliktiga hyresintäkter
  _line("3915", "3999", "R2"),
  _line("4000", "4999", "R5"),  # 40xx-49xx
  _line("5000", "6999", "R6"),  # 50xx-69xx
  _line("7000", "7699", "R7"),  # 70xx-76xx
  _line("7710", "7719", "R10"),
  _line("7720", "7729", "R9"),
  _line("7730", "7739", "R10"),
  _line("7740", "7749", "R8"),
  _line("7760", "7769", "R10"),
  _line("7770", "7779", "R9"),
  _line("7780", "7789", "R10"),
  _line("7790", "7799", "R8"),
  _line("7810", "7819", "R10"),
  _line("7820", "7829", "R9"),
  _line("7830", "7839", "R10"),
  _line("7840", "7849", "R9"),
  _line("7900", "7999", "R8"),  # 79xx
  _line("8010", "8019", "R4"),
  _signed("8020", "8039"),
  _line("8070", "8089", "R8"),
  _line("8110", "8119", "R4"),
  _signed("8120", "8139"),
  _line("8170", "8189", "R8"),
  _line("8200", "8219", "R4"),
  # 822x(+/-), 823x(+) on R4 and unsigned on R8, 824x(+/-): signed throughout.
  _signed("8220", "8249"),
  _line("8250", "8269", "R4"),
  _line("8270", "8289", "R8"),
  _signed("8290", "8299"),
  _line("8300", "8319", "R4"),
  _signed("8320", "8339"),
  _line("8340", "8349", "R4"),
  _signed("8350", "8359"),
  _line("8360", "8369", "R4"),
  _line("8370", "8389", "R8"),
  _line("8390", "8399", "R4"),
  _line("8400", "8429", "R8"),
  _signed("8430", "8439"),
  _line("8440", "8449", "R4"),
  _signed("8450", "8459"),
  _line("8460", "8469", "R8"),
  _line("8480", "8489", "R8"),
  _signed("8490", "8499"),
  # 88xx (bokslutsdispositioner) exactly as the table lists it: 881x, 886x,
  # 888x and 889x (+/-). 880x, 882x-884x (koncernbidrag, gottgörelser) and
  # 887x are absent, so they have no ruta and refuse the SRU file. 885x is
  # listed on both R9 and R10, to follow what is booked on it: 8852
  # (byggnader och markanläggningar) to R9; 8851 (immateriella), 8853
  # (maskiner och inventarier) and the group account 8850 to R10. The rest of
  # 88xx gets a named warning; a booked periodiseringsfond (881x) or skatt
  # (89xx) refuses the SRU file.
  _signed("8810", "8819"),
  _line("8850", "8851", "R10"),
  _line("8852", "8852", "R9"),
  _line("8853", "8859", "R10"),
  _signed("8860", "8869"),
  _signed("8880", "8899"),
  _line("8900", "8989", "R8"),  # 89xx exkl. 899x
)

# Balansräkning B1-B16 from the same BAS kopplingstabell (NE_EJ_K1, konton i BAS 2023), as (start, end, ruta). Disjoint and
# sorted. B10 Eget kapital lists 201x and 205x, but the form defines it as tillgångar - skulder, so it is computed, not summed.
# B14 Skatteskulder lists no account ("Inget redovisas här"): an enskild firma's tax is the owner's own. A balance account no
# range covers (25xx, 240x, 202x-204x, 206x-209x) is named in a warning and stays out of B11-B16, which leaves it inside B10.
NE_BALANCE_RANGES: tuple[tuple[str, str, NEBalansRuta], ...] = (
  ("1000", "1099", "B1"),
  ("1100", "1129", "B2"),
  ("1130", "1149", "B3"),
  ("1150", "1179", "B2"),
  ("1180", "1189", "B3"),
  ("1190", "1199", "B2"),
  ("1200", "1290", "B4"),
  ("1291", "1291", "B3"),
  ("1292", "1299", "B4"),
  ("1300", "1399", "B5"),
  ("1400", "1499", "B6"),
  ("1500", "1599", "B7"),
  ("1600", "1899", "B8"),
  ("1900", "1999", "B9"),
  ("2010", "2019", "B10"),
  ("2050", "2059", "B10"),
  ("2100", "2199", "B11"),
  ("2200", "2299", "B12"),
  ("2300", "2399", "B13"),
  ("2410", "2419", "B13"),
  ("2420", "2439", "B16"),
  ("2440", "2449", "B15"),
  ("2450", "2459", "B16"),
  ("2460", "2479", "B15"),
  ("2480", "2489", "B13"),
  ("2490", "2499", "B16"),
  ("2600", "2999", "B16"),
)

_BALANS_RUTOR: tuple[NEBalansRuta, ...] = (*NE_ASSET_RUTOR, "B10", *NE_LIABILITY_RUTOR)


@dataclass(frozen=True, slots=True)
class NamedBalance:
  """An account to name in a warning, with its debit-positive balance."""

  account_number: str
  account_name: str
  balance: Decimal

  def __str__(self) -> str:
    """ "8470 Egen post (100,00 kr debet)"."""
    side = "kredit" if self.balance < 0 else "debet"
    return f"{self.account_number} {self.account_name} ({format_currency(abs(self.balance), 'SEK', minimum_fraction_digits=2)} {side})"


@dataclass(frozen=True, slots=True)
class NEBalans:
  balans: dict[NEBalansRuta, int]
  breakdown: dict[NEBalansRuta, NEBreakdownPost]
  unmapped: list[NamedBalance]


def _name_accounts(accounts: Iterable[NamedBalance]) -> str:
  return ", ".join(str(account) for account in accounts)


def _account_name(account_names: Mapping[str, str], account_number: str) -> str:
  return account_names.get(account_number) or f"Konto {account_number}"


def ne_balans_ruta_for_account(account_number: str) -> NEBalansRuta | None:
  """The balansräkning row a balance account goes to, or None when no range covers it."""
  if not is_account_number(account_number):
    return None
  return next((ruta for start, end, ruta in NE_BALANCE_RANGES if start <= account_number <= end), None)


def ne_balans_from_balances(balances: Mapping[str, Decimal], account_names: Mapping[str, str]) -> NEBalans:
  """B1-B16 from balance accounts' closing balances (debit-positive). Assets are filed debit-positive, B11-B16
  credit-positive, each row in whole kronor with the öre dropped; B10 is the difference of those rows, so the balansräkning the
  form shows always ties. Year-end's result transfer only moves the result between 2010 and the result accounts, so the
  pre-closing books give the same assets and liabilities as the closed ones."""
  raw = dict.fromkeys(_BALANS_RUTOR, Decimal(0))
  breakdown: dict[NEBalansRuta, NEBreakdownPost] = {ruta: {"accounts": [], "total": 0} for ruta in _BALANS_RUTOR}
  unmapped: list[NamedBalance] = []
  for account_number, balance in balances.items():
    if abs(balance) < _ONE_ORE or not account_number.startswith(("1", "2")):
      continue
    ruta = ne_balans_ruta_for_account(account_number)
    # B10 is computed below as tillgångar minus skulder, so an equity account needs no row. Every BAS class 20 account is eget
    # kapital, including the aktiebolag ones (2091, 2099) that books imported from another system carry; the table names only
    # 2010-2019 and 2050-2059.
    if ruta == "B10" or account_number.startswith("20"):
      continue
    account_name = _account_name(account_names, account_number)
    if ruta is None:
      unmapped.append(NamedBalance(account_number, account_name, balance))
      continue
    amount = balance if ruta in NE_ASSET_RUTOR else -balance
    raw[ruta] += amount
    breakdown[ruta]["accounts"].append({"accountNumber": account_number, "accountName": account_name, "amount": whole_kronor(amount)})
  balans = {ruta: whole_kronor(raw[ruta]) for ruta in _BALANS_RUTOR}
  balans["B10"] = sum(balans[ruta] for ruta in NE_ASSET_RUTOR) - sum(balans[ruta] for ruta in NE_LIABILITY_RUTOR)
  for ruta in _BALANS_RUTOR:
    breakdown[ruta]["total"] = balans[ruta]
  return NEBalans(balans, breakdown, unmapped)


def ne_ruta_for_account(account_number: str, balance: Decimal | int) -> NERuta | None:
  """The ruta an account balance goes to, or None when no range covers the account. `balance` is debit minus credit."""
  if not is_account_number(account_number):
    return None
  found = next((r for r in NE_ACCOUNT_RANGES if r.start <= account_number <= r.end), None)
  if found is None:
    return None
  return found.income if balance < 0 else found.cost


def _is_result_account(account_number: str) -> bool:
  """An income statement account: class 3-8, except the result accounts 899x."""
  return account_number.startswith(("3", "4", "5", "6", "7", "8")) and not account_number.startswith("899")


def _is_bokslutsdisposition(account_number: str) -> bool:
  """Bokslutsdispositioner (88xx): AB accounts an enskild firma normally does not use."""
  return "8800" <= account_number <= "8899"


# Accounts an enskild firma never books, though the table gives them a ruta. Each refuses the SRU file; the amount stays in its
# ruta, so R11 is still the booked result.
_NEVER_BOOKED_BY_ENSKILD_FIRMA: tuple[tuple[str, str, str], ...] = (
  (
    # Avsättning and återföring are made only on the NE-bilaga, the opposite of an AB.
    "8810",
    "8819",
    "bokför en periodiseringsfond. En enskild firma bokför inte periodiseringsfond: avsättning och "
    + "återföring görs bara i deklarationen (NE-bilagan R34 och R32). SRU-filen kan inte laddas ner "
    + "förrän periodiseringsfonden är borttagen ur bokföringen.",
  ),
  (
    # Preliminär- och slutskatt are the owner's private tax: an eget uttag (2013), never a cost.
    "8900",
    "8989",
    "bokför skatt som en kostnad. En enskild firma bokför inte skatt i resultaträkningen: preliminärskatt "
    + "och slutlig skatt är ägarens egen skatt och bokförs som eget uttag (2013), återbetald skatt som "
    + "egen insättning (2018). SRU-filen kan inte laddas ner förrän skatten är ombokad.",
  ),
)


def _konto(accounts: list[NamedBalance]) -> str:
  return "Konto" if len(accounts) == 1 else "Kontona"


def _r11[N: (int, Decimal)](rutor: Mapping[NERuta, N], zero: N) -> tuple[N, N]:
  """(R1+R2+R3+R4, that less R5..R10)."""
  revenue = sum((rutor[ruta] for ruta in NE_REVENUE_RUTOR), zero)
  return revenue, revenue - sum((rutor[ruta] for ruta in NE_COST_RUTOR), zero)


async def generate_ne_declaration(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> NEDeclaration:
  """The NE declaration of a fiscal period."""
  repository = DeclarationRepository(session, company_id)
  period = await repository.fiscal_period(fiscal_period_id)
  if period is None:
    raise NEDeclarationError("Fiscal period not found")
  period_id: str = period["id"]

  settings = await repository.company_settings()
  identity = await company_identity_from(session, company_id, settings)
  entity_type = identity.entity_type
  if not is_entity_type(entity_type) or files_income_return(entity_type) != "NE":
    raise NEDeclarationError("NE declaration is only for enskild firma (sole proprietorship)")

  # R1-R11 are an income statement, so read the PRE-CLOSING books. The resultatavslut zeroes every P&L account against 2019/2099
  # at year-end, and NE-bilaga is always filed after bokslut, so including it would report an empty näringsverksamhet.
  # "exclude-final" drops only the result transfer into equity (ours, or one booked in the previous system or by hand):
  # avskrivningar and other bokslut entries also carry source_type 'year_end' and belong on the form.
  rows = (await reports.generate_trial_balance(session, company_id, period_id, closing_entry="exclude-final"))["rows"]
  account_names: dict[str, str] = {row["account_number"]: row["account_name"] for row in rows}
  balances: dict[str, Decimal] = {row["account_number"]: closing_net_debit(row) for row in rows}

  revenue_and_cost_rutor = (*NE_REVENUE_RUTOR, *NE_COST_RUTOR)
  breakdown: dict[str, NEBreakdownPost] = {ruta: {"accounts": [], "total": 0} for ruta in (*revenue_and_cost_rutor, "R11")}
  warnings: list[str] = []
  unmapped: list[NamedBalance] = []
  never_booked: list[list[NamedBalance]] = [[] for _ in _NEVER_BOOKED_BY_ENSKILD_FIRMA]
  # Untruncated ruta sums and the booked result, from the same rows.
  raw: dict[NERuta, Decimal] = dict.fromkeys(revenue_and_cost_rutor, Decimal(0))
  booked_result = Decimal(0)

  for account_number, balance in balances.items():
    if abs(balance) < _ONE_ORE or not _is_result_account(account_number):
      continue
    booked_result -= balance
    account = NamedBalance(account_number, _account_name(account_names, account_number), balance)
    ruta = ne_ruta_for_account(account_number, balance)
    if ruta is None:
      unmapped.append(account)
      continue

    # Net balance is debit - credit: revenue rutor carry it negated, cost rutor as is, so a credit on a cost account reduces its
    # ruta.
    amount = -balance if ruta in NE_REVENUE_RUTOR else balance
    raw[ruta] += amount
    breakdown[ruta]["accounts"].append({"accountNumber": account_number, "accountName": account.account_name, "amount": whole_kronor(amount)})

    never = next((i for i, (start, end, _) in enumerate(_NEVER_BOOKED_BY_ENSKILD_FIRMA) if start <= account_number <= end), None)
    if never is not None:
      never_booked[never].append(account)
    elif _is_bokslutsdisposition(account_number):
      warnings.append(
        f"Konto {account} är ett konto för bokslutsdispositioner som en enskild firma normalt inte använder. Beloppet "
        + f"ingår i {ruta} enligt BAS kopplingstabell för NE; kontrollera bokföringen."
      )
  booked_result = round_ore(booked_result)

  # Whole kronor, öre truncated toward zero (SFL 22 kap. 1 §).
  truncated: dict[NERuta, int] = {ruta: whole_kronor(amount) for ruta, amount in raw.items()}
  total_revenue, r11 = _r11(truncated, 0)
  rutor: dict[str, int] = {**truncated, "R11": r11}
  for ruta_name, total in rutor.items():
    breakdown[ruta_name]["total"] = total

  # R11 may differ from the booked result only by the öre truncation of R1-R10: compared untruncated, the two are equal to the
  # öre unless an account is missing from the rutor.
  unexplained = round_ore(booked_result - round_ore(_r11(raw, Decimal(0))[1]))
  sru_blockers: list[str] = []
  if unmapped or unexplained != 0:
    parts: list[str] = []
    if unmapped:
      parts.append(f"{_konto(unmapped)} {_name_accounts(unmapped)} hör inte till någon ruta i NE-bilagan.")
    if unexplained != 0:
      parts.append(f"R11 blir {format_currency(r11)} men bokfört resultat är {format_currency(booked_result, 'SEK', minimum_fraction_digits=2)}.")
    parts.append("SRU-filen kan inte laddas ner förrän beloppen är bokförda på BAS-konton som hör till en ruta.")
    sru_blockers.append(" ".join(parts))
  for (_, _, explain), accounts in zip(_NEVER_BOOKED_BY_ENSKILD_FIRMA, never_booked, strict=True):
    if accounts:
      sru_blockers.append(f"{_konto(accounts)} {_name_accounts(accounts)} {explain}")
  warnings = [*sru_blockers, *warnings]

  # Balansräkning B1-B16 from the same rows.
  balans = ne_balans_from_balances(balances, account_names)
  if balans.unmapped:
    warnings.append(
      f"{_konto(balans.unmapped)} {_name_accounts(balans.unmapped)} hör inte till någon rad i NE-bilagans balansräkning "
      + "(B14 Skatteskulder ska vara tom för en enskild firma: ägarens skatt bokförs som eget uttag, 2013). "
      + "Beloppet ingår därför i B10 Eget kapital; kontrollera bokföringen."
    )

  if not period["is_closed"]:
    warnings.append("Räkenskapsåret är inte stängt; deklarationen kan genereras, men siffrorna kan ändras om fler bokföringar görs.")
  if r11 == 0 and total_revenue == 0:
    warnings.append("Inga bokförda intäkter eller kostnader hittades för perioden.")

  # Sida 2 R13 and R14: representation, föreningsavgifter, böter and the skattekonto's kostnadsränta added back, its inkomstränta
  # taken out (Skatteverket, "Skattemässiga justeringar" for the NE-bilaga), read the way INK2S reads them, from the same trial
  # balance as R1-R11.
  adjustments = await reports.load_booked_tax_adjustments(session, company_id, period_id, entity_type, rows)

  def sida2_items(adjustment_type: str) -> list[NESida2Item]:
    return [
      {"accountNumber": item["accountNumber"], "description": item["description"], "amount": item["amount"]}
      for item in adjustments["items"]
      if item["included"] and item["amount"] > 0 and item["adjustmentType"] == adjustment_type
    ]

  r13 = whole_kronor(amount_of(adjustments["nonDeductibleExpenses"]))
  r14 = whole_kronor(amount_of(adjustments["nonTaxableIncome"]))
  setting: Callable[[str], Any] = (settings or {}).get
  return {
    "fiscalYear": {
      "id": period_id,
      "name": period["name"],
      "start": period["period_start"],
      "end": period["period_end"],
      "isClosed": period["is_closed"],
    },
    "rutor": rutor,
    "breakdown": breakdown,
    "balans": balans.balans,
    "balansBreakdown": balans.breakdown,
    "sida2": {"R12": r11, "R13": r13, "R14": r14},
    "sida2Breakdown": {
      "R13": {"items": sida2_items("non_deductible_expense"), "total": r13},
      "R14": {"items": sida2_items("non_taxable_income"), "total": r14},
    },
    "companyInfo": {
      "companyName": setting("company_name") or "Okänt företag",
      "orgNumber": identity.org_number,
      "entityType": entity_type,
      "addressLine1": setting("address_line1") or None,
      "postalCode": setting("postal_code") or None,
      "city": setting("city") or None,
      "email": setting("email") or None,
    },
    "warnings": warnings,
    "bookedResult": booked_result,
    "sruBlockers": sru_blockers,
  }
