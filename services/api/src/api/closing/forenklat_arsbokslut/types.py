"""The förenklat årsbokslut as its doors answer it, keyed as the wire is (src/lib/bokslut/forenklat-arsbokslut/types.ts). One
räkenskapsår's books are a TrialBalancePair: the balansräkning reads `full`, the resultaträkning `pre_closing`."""

from decimal import Decimal
from typing import Literal, NotRequired, TypedDict


class K1PostAccount(TypedDict):
  """An account behind a post, for the JSON and the screen. The PDF never shows accounts."""

  account_number: str
  account_name: str
  current: Decimal
  previous: Decimal | None


class K1StatementRow(TypedDict):
  kind: Literal["rubrik", "post", "summa"]
  key: str
  label: str
  # None on a rubrik.
  current: Decimal | None
  # None on a rubrik, and on every row when there is no comparison year.
  previous: Decimal | None
  # Posts only.
  accounts: NotRequired[list[K1PostAccount]]


# The first six refuse the PDF while any of them holds. The others are warnings: the document can be made, but something needs
# a look.
type K1CheckCode = Literal[
  "YEAR_NOT_CLOSED",
  "ACCOUNT_OUTSIDE_LAYOUT",
  "AVSATTNING_BOOKED",
  "BALANCE_SHEET_UNBALANCED",
  "RESULT_DIFFERS_FROM_CLOSING_ACCOUNT",
  "ELIGIBILITY_NOT_CONFIRMED",
  "PREPAID_MEMBER_FEES",
  "MEMBER_FEE_RECEIVABLES",
  "NETTOOMSATTNING_ABOVE_LIMIT",
  "COMPARATIVE_YEAR_UNAVAILABLE",
  "COMPARATIVE_YEAR_DERIVED",
  "COMPARATIVE_YEAR_UNBALANCED",
]


class K1Check(TypedDict):
  code: K1CheckCode
  message: str


class K1Amounts(TypedDict):
  current: Decimal
  previous: Decimal | None


class K1Totals(TypedDict):
  aretsOverUnderskott: K1Amounts
  summaTillgangar: K1Amounts
  summaEgetKapitalOchSkulder: K1Amounts
  # Nettoomsättning as BFL 1 kap. 2 § reads it for a förening: medlemsavgifter, gåvor och bidrag, övriga verksamhetsintäkter
  # and försäljningsintäkter.
  nettoomsattning: K1Amounts


class K1Computation(TypedDict):
  resultatrakning: list[K1StatementRow]
  balansrakning: list[K1StatementRow]
  totals: K1Totals
  blockers: list[K1Check]
  warnings: list[K1Check]
