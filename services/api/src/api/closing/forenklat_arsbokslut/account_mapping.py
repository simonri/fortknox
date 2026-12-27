"""BAS 2026 accounts to the posts of BFNAR 2010:1 bilaga 2 (src/lib/bokslut/forenklat-arsbokslut/account-mapping.ts).

No official mapping exists: BAS publishes none for ideella föreningar under K1 (its K1 material is for enskilda näringsidkare
and maps to NE rows), so this table is ours. It follows the BFN definitions of each post (BFNAR 2010:1 chapters 2, 6 and 7 with
the commentary) and, where those do not decide, the BAS coupling for INK3R (INK3_P1-241119.xlsx, Ideella föreningar, stiftelser
m.fl.), whose rows are close to bilaga 2. It must be reviewed by an accountant before the förenklat årsbokslut leaves beta (the
2026-09-08 decision on förening rules).

Every BAS account in classes 1-8 lands in exactly one post or in exactly one excluded range (pinned by
tests/closing/test_forenklat_arsbokslut_account_mapping.py). The ranges are disjoint; order does not matter.

Choices worth a reviewer's eye:

- 3901 Medlemsavgifter is the seeded account (BAS has none, INK3R note 1).
- 3902-3909 are free BAS sub-accounts under 3900; BAS has no account for övriga verksamhetsintäkter (course, training and
  service fees, BFN commentary to 7.5), so a förening that wants the post creates one there.
- 3980-3989 (offentliga bidrag, BFNAR 2010:1 2.1) and 3993 (donationer och gåvor, 2.3) are Gåvor och bidrag; the rest of
  38xx-39xx is Övriga intäkter.
- 4xxx (varuinköp and lagerförändring) is Försäljningskostnader, as in BFN example 7-10; 67xx (särskilt för ideella
  föreningar) is Verksamhetskostnader, as the stipendier in BFN example 5-2.
- Förskott to leverantörer (148x) and every skattefordran are Övriga fordringar (6.51, 6.54); 17xx too, since bilaga 2 has no
  post for förutbetalda kostnader och upplupna intäkter.
- Förskott from kunder (242x-243x, 2450) and 29xx are Övriga skulder (6.73-6.77); lagstadgade avgifter, personalskatt and moms
  are Skatteskulder (6.72).
- 80xx-87xx go to Finansiella intäkter or Finansiella kostnader by the sign of each account's balance; income and cost are
  never netted across accounts."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from api.closing.forenklat_arsbokslut.bilaga2 import K1Post
from api.common.invariants.account_number import is_account_number
from api.money import Number, to_double

# avsattning: avsättningar are not allowed under K1 (BFNAR 2010:1 6.68).
# other_form_equity: equity accounts of another legal form (enskild firma, aktiebolag, ekonomisk förening).
# result_account: årets resultat accounts (899x), where the result is computed and never a post.
type K1ExclusionReason = Literal["avsattning", "other_form_equity", "result_account"]


@dataclass(frozen=True, slots=True)
class K1AccountRange:
  start: str
  end: str
  # The post a credit balance (an income, a liability) goes to.
  credit: K1Post
  # The post a debit balance (a cost, an asset) goes to.
  debit: K1Post


@dataclass(frozen=True, slots=True)
class K1ExcludedRange:
  start: str
  end: str
  reason: K1ExclusionReason


def post(start: str, end: str, target: K1Post) -> K1AccountRange:
  return K1AccountRange(start, end, target, target)


def financial(start: str, end: str) -> K1AccountRange:
  """A credit balance is a financial income, a debit balance a financial cost."""
  return K1AccountRange(start, end, "finansiellaIntakter", "finansiellaKostnader")


K1_ACCOUNT_RANGES: tuple[K1AccountRange, ...] = (
  # Tillgångar
  post("1000", "1099", "immateriellaAnlaggningstillgangar"),
  post("1100", "1199", "byggnaderOchMark"),
  post("1200", "1299", "inventarier"),
  post("1300", "1359", "finansiellaPlaceringar"),
  # Lån till närstående, uppskjuten skattefordran, andra långfristiga fordringar.
  post("1360", "1399", "ovrigaFordringar"),
  post("1400", "1479", "varulager"),
  # Förskott till leverantörer (6.51).
  post("1480", "1489", "ovrigaFordringar"),
  post("1490", "1499", "varulager"),
  post("1500", "1599", "kundfordringar"),
  post("1600", "1799", "ovrigaFordringar"),
  post("1800", "1899", "finansiellaPlaceringar"),
  post("1900", "1999", "kassaOchBank"),
  # Eget kapital: 2060-2068 and the ändamålsbestämda medel 2070-2079 (6.67).
  # The form"s closing account (2069) is moved to Årets över-/underskott by
  # the engine, which reads it from the legal form profile.
  post("2060", "2079", "balanseradeOverUnderskott"),
  post("2100", "2199", "obeskattadeReserver"),
  # Skulder
  post("2300", "2419", "laneskulder"),
  # Förskott från kunder, ej inlösta presentkort, pågående arbeten (6.73).
  post("2420", "2439", "ovrigaSkulder"),
  post("2440", "2449", "leverantorsskulder"),
  # Fakturerad men ej upparbetad intäkt: a förskott (6.73).
  post("2450", "2459", "ovrigaSkulder"),
  post("2460", "2479", "leverantorsskulder"),
  post("2480", "2489", "laneskulder"),
  post("2490", "2499", "ovrigaSkulder"),
  post("2500", "2739", "skatteskulder"),
  post("2740", "2839", "ovrigaSkulder"),
  post("2840", "2849", "laneskulder"),
  # Avräkning för skatter och avgifter (skattekonto), anståndsbelopp.
  post("2850", "2859", "skatteskulder"),
  post("2860", "2999", "ovrigaSkulder"),
  # Intäkter
  post("3000", "3799", "forsaljningsintakter"),
  post("3800", "3900", "ovrigaIntakter"),
  post("3901", "3901", "medlemsavgifter"),
  post("3902", "3909", "ovrigaVerksamhetsintakter"),
  post("3910", "3979", "ovrigaIntakter"),
  post("3980", "3989", "gavorOchBidrag"),
  post("3990", "3992", "ovrigaIntakter"),
  post("3993", "3993", "gavorOchBidrag"),
  post("3994", "3999", "ovrigaIntakter"),
  # Kostnader
  post("4000", "4999", "forsaljningskostnader"),
  post("5000", "6699", "ovrigaExternaKostnader"),
  post("6700", "6799", "verksamhetskostnader"),
  post("6800", "6999", "ovrigaExternaKostnader"),
  post("7000", "7699", "personalkostnader"),
  post("7700", "7739", "avOchNedskrivningar"),
  # Nedskrivning and återföring on vissa omsättningstillgångar (INK3R 6.10).
  post("7740", "7749", "ovrigaKostnader"),
  post("7750", "7789", "avOchNedskrivningar"),
  post("7790", "7799", "ovrigaKostnader"),
  post("7800", "7899", "avOchNedskrivningar"),
  post("7900", "7999", "ovrigaKostnader"),
  # Finansiella poster, bokslutsdispositioner, skatt
  financial("8000", "8799"),
  post("8800", "8899", "bokslutsdispositioner"),
  post("8900", "8989", "skatt"),
)

K1_EXCLUDED_RANGES: tuple[K1ExcludedRange, ...] = (
  K1ExcludedRange("2000", "2059", "other_form_equity"),
  K1ExcludedRange("2080", "2099", "other_form_equity"),
  K1ExcludedRange("2200", "2299", "avsattning"),
  K1ExcludedRange("8990", "8999", "result_account"),
)


def _range_of[R: (K1AccountRange, K1ExcludedRange)](account_number: str, ranges: Sequence[R]) -> R | None:
  if not is_account_number(account_number):
    return None
  return next((r for r in ranges if r.start <= account_number <= r.end), None)


def k1_range_for_account(account_number: str) -> K1AccountRange | None:
  """The range an account belongs to, None for an excluded account or one outside BAS classes 1-8."""
  return _range_of(account_number, K1_ACCOUNT_RANGES)


def k1_exclusion_for_account(account_number: str) -> K1ExclusionReason | None:
  """Why an account is left out of every post, None when it is not excluded."""
  excluded = _range_of(account_number, K1_EXCLUDED_RANGES)
  return excluded.reason if excluded else None


def k1_post_for_account(account_number: str, balance: Number) -> K1Post | None:
  """The post an account balance goes to. `balance` is debit minus credit; a range whose two sides differ (the financial ones)
  picks by its sign."""
  found = k1_range_for_account(account_number)
  if found is None:
    return None
  return found.credit if to_double(balance) < 0 else found.debit


def is_statement_account(account_number: str) -> bool:
  """Balance sheet and income statement accounts: BAS classes 1-8."""
  return is_account_number(account_number) and "1000" <= account_number <= "8999"


def is_result_account(account_number: str) -> bool:
  """Income statement accounts: BAS classes 3-8."""
  return is_account_number(account_number) and "3000" <= account_number <= "8999"
