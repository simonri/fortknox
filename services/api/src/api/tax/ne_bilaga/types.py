"""The rutor, labels and shapes of the NE-bilaga. Port of src/lib/reports/ne-bilaga/types.ts.

- rutor (sida 1, räkenskapsschema): R1 försäljning och utfört arbete samt övriga momspliktiga intäkter, R2 momsfria intäkter,
  R3 bil- och bostadsförmån m.m. (no BAS account), R4 ränteintäkter m.m., R5 varor och legoarbeten, R6 övriga externa
  kostnader, R7 anställd personal, R8 räntekostnader m.m., R9 av- och nedskrivningar byggnader och markanläggningar, R10 av-
  och nedskrivningar maskiner, inventarier och immateriella, R11 bokfört resultat (R1+R2+R3+R4 - R5..R10). Which BAS accounts
  feed each one: NE_ACCOUNT_RANGES in engine.py (BAS kopplingstabell NE_EJ_K1).
- balans (sammandrag, B1-B16) at the end of the räkenskapsår: NE_BALANCE_RANGES in engine.py. B10 is the form's "Eget kapital
  (tillgångar - skulder)": assets less B11-B16. Nothing is reported on B14 for an enskild firma.
- sida2: the rows the books give. R12 is R11 carried over; R13 and R14 are the year's tax adjustments, with the accounts and
  saved figures behind them. R15-R28 are the owner's.

Every ruta is hela kronor, an int here.
"""

from decimal import Decimal
from typing import Literal, NamedTuple, TypedDict

from api.companies.entity_type import EntityType

# A ruta an account balance is reported in: every ruta except the computed R11.
type NERuta = Literal["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R10"]
type NEBalansRuta = Literal["B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9", "B10", "B11", "B12", "B13", "B14", "B15", "B16"]

NE_REVENUE_RUTOR: tuple[NERuta, ...] = ("R1", "R2", "R3", "R4")
NE_COST_RUTOR: tuple[NERuta, ...] = ("R5", "R6", "R7", "R8", "R9", "R10")

# B1-B16 as the form names them (Skatteverket's labels, Swedish in every locale).
NE_BALANS_LABELS: dict[NEBalansRuta, str] = {
  "B1": "Immateriella anläggningstillgångar",
  "B2": "Byggnader och markanläggningar",
  "B3": "Mark och andra tillgångar som inte får skrivas av",
  "B4": "Maskiner och inventarier",
  "B5": "Övriga anläggningstillgångar",
  "B6": "Varulager",
  "B7": "Kundfordringar",
  "B8": "Övriga fordringar",
  "B9": "Kassa och bank",
  "B10": "Eget kapital (tillgångar - skulder)",
  "B11": "Obeskattade reserver",
  "B12": "Avsättningar",
  "B13": "Låneskulder",
  "B14": "Skatteskulder",
  "B15": "Leverantörsskulder",
  "B16": "Övriga skulder",
}

# The asset rows B1-B9 and the rows B11-B16 that B10 is the difference of.
NE_ASSET_RUTOR: tuple[NEBalansRuta, ...] = ("B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9")
NE_LIABILITY_RUTOR: tuple[NEBalansRuta, ...] = ("B11", "B12", "B13", "B14", "B15", "B16")

# Skatteverket's labels for the sida 2 rows (SKV 2161), Swedish in every locale.
NE_SIDA2_LABELS: dict[Literal["R12", "R13", "R14"], str] = {
  "R12": "Bokfört resultat",
  "R13": "Bokförda kostnader som inte ska dras av",
  "R14": "Bokförda intäkter som inte ska tas upp",
}


class NEAccountRange(NamedTuple):
  """One range of BAS accounts and the ruta its balance goes to. `income` takes a credit balance, `cost` a debit balance: the
  same ruta for most ranges, R4/R8 where BAS marks the accounts (+)/(-) because one account can be either."""

  start: str
  end: str
  income: NERuta
  cost: NERuta


class NEFiscalYear(TypedDict):
  id: str
  name: str
  start: str
  end: str
  isClosed: bool


class NEBreakdownAccount(TypedDict):
  accountNumber: str
  accountName: str
  amount: int


class NEBreakdownPost(TypedDict):
  accounts: list[NEBreakdownAccount]
  total: int


class NESida2Item(TypedDict):
  accountNumber: str | None
  description: str
  amount: Decimal


class NESida2Post(TypedDict):
  items: list[NESida2Item]
  total: int


class NECompanyInfo(TypedDict):
  companyName: str
  # The owner's personnummer.
  orgNumber: str | None
  entityType: EntityType
  addressLine1: str | None
  postalCode: str | None
  city: str | None
  email: str | None


class NEDeclaration(TypedDict):
  fiscalYear: NEFiscalYear
  # R1-R11.
  rutor: dict[str, int]
  breakdown: dict[str, NEBreakdownPost]
  # B1-B16, with the accounts behind each row (B10 has none: it is the difference).
  balans: dict[NEBalansRuta, int]
  balansBreakdown: dict[NEBalansRuta, NEBreakdownPost]
  # R12-R14.
  sida2: dict[str, int]
  sida2Breakdown: dict[str, NESida2Post]
  companyInfo: NECompanyInfo
  warnings: list[str]
  # The booked result (to the öre) from the same pre-closing trial balance: what R11 must equal, up to the öre truncation of
  # R1-R10.
  bookedResult: Decimal
  # Why the SRU file is refused (an account without a ruta, R11 differing from bookedResult, a booked periodiseringsfond or a
  # booked skatt). Empty when it can be filed; each text is also in warnings.
  sruBlockers: list[str]
