"""Momsdeklaration box mapping for Swedish VAT returns (src/lib/vat/moms-box-mapping.ts).

Maps BAS accounts to the box (ruta) of the momsdeklaration filed with Skatteverket (SKV 4700). Used by the Export VAT
Monitor (full box overview) and the EU Sales List (cross-validation against box 35/39).

https://www.skatteverket.se/foretag/moms/deklareramoms/fyllaimomsdeklarationen
"""

from collections.abc import Mapping
from typing import Final, Literal, NotRequired, TypedDict

from api.common.js_regex import js_re

type MomsBox = Literal[
  "05",  # Momspliktig försäljning (taxable sales)
  "06",  # Momspliktiga uttag (taxable withdrawals)
  "07",  # Vinstmarginalbeskattning (margin scheme)
  "08",  # Hyresinkomster frivillig beskattning (rental)
  "10",  # Utgående moms 25%
  "11",  # Utgående moms 12%
  "12",  # Utgående moms 6%
  "20",  # Inköp varor från EU
  "21",  # Inköp tjänster från EU
  "22",  # Inköp tjänster utanför EU
  "23",  # Inköp varor Sverige omvänd skattskyldighet
  "24",  # Inköp tjänster Sverige omvänd skattskyldighet
  "30",  # Utgående moms inköp 25%
  "31",  # Utgående moms inköp 12%
  "32",  # Utgående moms inköp 6%
  "35",  # Varuförsäljning till annat EU-land
  "36",  # Varuförsäljning utanför EU (export)
  "37",  # Mellanmans inköp trepartshandel
  "38",  # Mellanmans försäljning trepartshandel
  "39",  # Tjänsteförsäljning EU (huvudregeln)
  "40",  # Övrig försäljning av tjänster utomlands
  "41",  # Försäljning omvänd skattskyldighet Sverige
  "42",  # Övrig försäljning m.m.
  "48",  # Ingående moms att dra av
  "49",  # Moms att betala eller få tillbaka
  "50",  # Importbeskattningsunderlag
  "60",  # Importmoms 25%
  "61",  # Importmoms 12%
  "62",  # Importmoms 6%
]

# Which side of the account's balance a ruta reads.
type VatAccountSide = Literal["credit", "debit"]

# The purchase type of a reverse-charge or import basis account: rutor 20, 21, 22, 23, 24 and 50 in this order. Basis
# accounts come in threes, one per momssats.
type VatBasisKind = Literal["eu_goods", "eu_services", "non_eu_services", "domestic_goods", "domestic_services", "import"]


class VatBasis(TypedDict):
  kind: VatBasisKind
  rate: float  # 0.25, 0.12 or 0.06


class VatAccount(TypedDict):
  box: MomsBox
  side: VatAccountSide
  basis: NotRequired[VatBasis]
  """Basis accounts only: the purchase type and the momssats it books at."""
  declared: NotRequired[Literal[False]]
  """False: labels the account with a ruta (Export VAT Monitor, EU Sales List, voucher-line codes) but stays out of the
  momsdeklaration figures and the settlement shape detector (ACCOUNT_RUTA in lib/reports/vat-declaration.ts)."""


def _credit(box: MomsBox) -> VatAccount:
  return {"box": box, "side": "credit"}


def _debit(box: MomsBox) -> VatAccount:
  return {"box": box, "side": "debit"}


def _basis(box: MomsBox, kind: VatBasisKind, rate: float) -> VatAccount:
  return {"box": box, "side": "debit", "basis": {"kind": kind, "rate": rate}}


# The BAS accounts mapped to a momsdeklaration ruta (SKV 4700), the one table. Everything else is derived from it:
# ACCOUNT_TO_BOX below, the declaration's ACCOUNT_RUTA and VAT_ACCOUNTS (api.reports), the reverse-charge basis sets of
# api.bookkeeping.vat_entries and api.reports.vat_filing_gate, and the basis account per purchase type and sats
# (vat_basis_account). The mapping follows the BAS 2026 chart and Skatteverket's BAS-to-ruta spec
# (.claude/skills/swedish-vat/references/vat-compliance-reference.md §7, §8).
#
# A company's OWN class 3 accounts marked with a moms-sats join ruta 05 on top of this list
# (fetchDynamicRuta05Accounts, #1261): this table only covers the accounts the product itself seeds.
#
# The vilande accounts (VILANDE_VAT_ACCOUNTS) are deliberately absent: their moms is reported once it is moved to the
# ordinary account, never while it rests (the reference above, §8: ruta "Transferred"). Mapped to the same ruta as that
# account, the move nets to zero and the moms never reaches a declaration (crm#1562).
#
# Object.entries order: JS iterates integer-like keys ascending, so the table is sorted by account.
VAT_ACCOUNT_TABLE: Final[Mapping[str, VatAccount]] = dict(sorted({
  # Output VAT 25% → ruta 10
  "2610": _credit("10"),  # Utgående moms 25% (summary/parent)
  "2611": _credit("10"),  # Försäljning inom Sverige
  "2612": _credit("10"),  # Egna uttag
  "2613": _credit("10"),  # Uthyrning (frivillig skattskyldighet)
  "2616": _credit("10"),  # Vinstmarginalbeskattning
  # Output VAT 12% → ruta 11
  "2620": _credit("11"),  # Utgående moms 12% (summary/parent)
  "2621": _credit("11"),
  "2622": _credit("11"),  # Egna uttag
  "2623": _credit("11"),  # Uthyrning
  "2626": _credit("11"),  # VMB
  # Output VAT 6% → ruta 12
  "2630": _credit("12"),  # Utgående moms 6% (summary/parent)
  "2631": _credit("12"),
  "2632": _credit("12"),  # Egna uttag
  "2633": _credit("12"),  # Uthyrning
  "2636": _credit("12"),  # VMB
  # Reverse charge output VAT → ruta 30/31/32
  "2614": _credit("30"),
  "2624": _credit("31"),
  "2634": _credit("32"),
  # Input VAT → ruta 48
  "2640": _debit("48"),  # Ingående moms (summary/parent)
  "2641": _debit("48"),  # Debiterad ingående moms
  "2642": _debit("48"),  # Frivillig skattskyldighet
  "2645": _debit("48"),  # Förvärv utlandet (EU/non-EU RC)
  "2646": _debit("48"),  # Uthyrning
  "2647": _debit("48"),  # Omvänd skattskyldighet i Sverige
  "2649": _debit("48"),  # Blandad verksamhet
  # Import VAT (since 2015, via momsdeklaration) → ruta 60/61/62
  "2615": _credit("60"),  # Import 25%
  "2625": _credit("61"),  # Import 12%
  "2635": _credit("62"),  # Import 6%
  # Revenue: domestic taxable sales → ruta 05
  "3000": _credit("05"),  # Försäljning inom Sverige (summary/parent)
  "3001": _credit("05"),
  "3002": _credit("05"),
  "3003": _credit("05"),
  # Revenue: momspliktiga uttag → ruta 06
  "3401": _credit("06"),
  "3402": _credit("06"),
  "3403": _credit("06"),
  # Revenue: rent under frivillig skattskyldighet → ruta 08. Its output VAT
  # is on 2613/2623/2633 (rutor 10-12). 3911/3912 (Hyres- and
  # Arrendeintäkter) stay out: they hold exempt rent too, so the account's
  # momskod decides their ruta.
  "3913": _credit("08"),  # Frivilligt momspliktiga hyresintäkter
  # Revenue: EU goods/services → ruta 35/39
  "3108": _credit("35"),  # Varuförsäljning till EU
  # Trepartshandel. A declared account here also widens p_ruta_accounts,
  # which is the settlement SHAPE detector: an entry touching one of them AND
  # 2650/1650 is classified a momsredovisning and dropped from the totals.
  # Accepted because the scheme carries no VAT, so such a voucher has no
  # reason to touch the clearing account, and every other revenue account in
  # this table already lives with the same rule.
  "3107": _credit("38"),  # Mellanmans försäljning, trepartshandel
  "3308": _credit("39"),  # Tjänsteförsäljning till EU
  # Revenue: export/other → ruta 36/40/42
  "3105": _credit("36"),  # Varuförsäljning export
  "3305": _credit("40"),  # Tjänsteförsäljning export
  "3004": _credit("42"),  # Momsfri försäljning (AB)
  "3100": _credit("42"),  # Momsfria intäkter (EF)
  "3404": _credit("42"),  # Momsfria uttag
  "3980": _credit("42"),  # Erhållna offentliga stöd m.m.
  "3994": _credit("42"),  # Övriga rörelseintäkter momsfria
  # Revenue: omvänd skattskyldighet inom Sverige → ruta 41. The seller books
  # NO output VAT (the buyer accounts for it via rutor 23-24/30-32), so these
  # deliberately stay OUT of the ruta 05-08 vs 10-12 pairing checks.
  "3231": _credit("41"),  # Försäljning byggsektorn, omvänd betalningsskyldighet
  "3232": _credit("41"),  # Omvänd betalningsskyldighet, övriga (skrot m.m.)
  "3233": _credit("41"),  # Omvänd betalningsskyldighet, övriga
  # Reverse-charge purchase bases (debit on cost accounts) → ruta 20-24, 50
  "4512": _debit("37"),  # Mellanmans inköp, trepartshandel
  "4515": _basis("20", "eu_goods", 0.25),  # Inköp varor EU 25%
  "4516": _basis("20", "eu_goods", 0.12),  # Inköp varor EU 12%
  "4517": _basis("20", "eu_goods", 0.06),  # Inköp varor EU 6%
  "4535": _basis("21", "eu_services", 0.25),  # Inköp tjänster EU 25% (huvudregeln)
  "4536": _basis("21", "eu_services", 0.12),  # Inköp tjänster EU 12%
  "4537": _basis("21", "eu_services", 0.06),  # Inköp tjänster EU 6%
  "4531": _basis("22", "non_eu_services", 0.25),  # Inköp tjänster utanför EU 25%
  "4532": _basis("22", "non_eu_services", 0.12),  # Inköp tjänster utanför EU 12%
  "4533": _basis("22", "non_eu_services", 0.06),  # Inköp tjänster utanför EU 6%
  "4415": _basis("23", "domestic_goods", 0.25),  # Inköp varor SE omvänd skattskyldighet 25%
  "4416": _basis("23", "domestic_goods", 0.12),  # Inköp varor SE omvänd skattskyldighet 12%
  "4417": _basis("23", "domestic_goods", 0.06),  # Inköp varor SE omvänd skattskyldighet 6%
  "4425": _basis("24", "domestic_services", 0.25),  # Inköp tjänster SE omvänd skattskyldighet 25%
  "4426": _basis("24", "domestic_services", 0.12),  # Inköp tjänster SE omvänd skattskyldighet 12%
  "4427": _basis("24", "domestic_services", 0.06),  # Inköp tjänster SE omvänd skattskyldighet 6%
  "4545": _basis("50", "import", 0.25),  # Beskattningsunderlag import 25%
  "4546": _basis("50", "import", 0.12),  # Beskattningsunderlag import 12%
  "4547": _basis("50", "import", 0.06),  # Beskattningsunderlag import 6%
  # Labels only (declared: false): the frakter accounts follow the goods
  # treatment, and 3109 is the older trepartshandel sales account.
  "3521": {**_credit("35"), "declared": False},  # Fakturerade frakter EU
  "3522": {**_credit("36"), "declared": False},  # Fakturerade frakter export
  "3109": {**_credit("38"), "declared": False},  # Mellanmans försäljning trepartshandel
}.items()))  # fmt: skip

# BAS account to momsdeklaration box, for every account in the table (declared or label-only): the answer to "which moms
# box does this BAS account contribute to?" for cross-validation (Export VAT Monitor, EU Sales List) and any UI that
# labels a journal line by its declaration ruta.
ACCOUNT_TO_BOX: Final[Mapping[str, MomsBox]] = {account: row["box"] for account, row in VAT_ACCOUNT_TABLE.items()}

# (account, kind, rate) of the basis rows.
_BASIS_ACCOUNTS: Final[tuple[tuple[str, VatBasisKind, float], ...]] = tuple(
  (account, row["basis"]["kind"], row["basis"]["rate"]) for account, row in VAT_ACCOUNT_TABLE.items() if "basis" in row
)


def reverse_charge_basis_accounts(rate: float | None = None) -> list[str]:
  """reverseChargeBasisAccounts: the reverse-charge basis accounts (rutor 20-24), optionally at one sats: every basis
  account except import (4545-4547, ruta 50), which is import VAT, not reverse charge."""
  return [account for account, kind, r in _BASIS_ACCOUNTS if kind != "import" and (rate is None or r == rate)]


def import_basis_accounts() -> list[str]:
  """importBasisAccounts: the import basis accounts (4545-4547, ruta 50): import VAT, not reverse charge."""
  return [account for account, kind, _ in _BASIS_ACCOUNTS if kind == "import"]


def vat_basis_account(kind: VatBasisKind, rate: float) -> str | None:
  """vatBasisAccount: the basis account for a purchase type at a sats (EU goods at 12 % is 4516), or None for any other
  sats."""
  return next((account for account, k, r in _BASIS_ACCOUNTS if k == kind and r == rate), None)


# Swedish labels for each momsdeklaration box.
BOX_LABELS: Final[dict[MomsBox, str]] = {
  "05": "Momspliktig försäljning",
  "06": "Momspliktiga uttag",
  "07": "Vinstmarginalbeskattning",
  "08": "Hyresinkomster (frivillig beskattning)",
  "10": "Utgående moms 25%",
  "11": "Utgående moms 12%",
  "12": "Utgående moms 6%",
  "20": "Inköp varor från EU",
  "21": "Inköp tjänster från EU",
  "22": "Inköp tjänster utanför EU",
  "23": "Inköp varor Sverige (omvänd skattskyldighet)",
  "24": "Inköp tjänster Sverige (omvänd skattskyldighet)",
  "30": "Utgående moms på inköp 25%",
  "31": "Utgående moms på inköp 12%",
  "32": "Utgående moms på inköp 6%",
  "35": "Varuförsäljning till annat EU-land",
  "36": "Varuförsäljning utanför EU (export)",
  "37": "Mellanmans inköp vid trepartshandel",
  "38": "Mellanmans försäljning vid trepartshandel",
  "39": "Tjänsteförsäljning till EU (huvudregeln)",
  "40": "Övrig försäljning av tjänster utomlands",
  "41": "Försäljning med omvänd skattskyldighet (Sverige)",
  "42": "Övrig försäljning m.m.",
  "48": "Ingående moms att dra av",
  "49": "Moms att betala eller få tillbaka",
  "50": "Beskattningsunderlag vid import",
  "60": "Importmoms 25%",
  "61": "Importmoms 12%",
  "62": "Importmoms 6%",
}


def get_box_for_account(account_number: str) -> MomsBox | None:
  """getBoxForAccount: the momsdeklaration box for a BAS account number, None for an account no ruta reads."""
  return ACCOUNT_TO_BOX.get(account_number)


# BAS vilande moms: 2618/2628/2638 utgående, 2648 ingående. Moms that rests until a later event (payment under
# kontantmetoden, a jämkning or frivillig skattskyldighet being granted) and is declared when moved to 2611/2621/2631/2641.
# No ruta reads the vilande account itself, so it is not in VAT_ACCOUNT_TABLE and is_declaration_vat_account leaves it out:
# a period's flow on it is not moms the declaration misses.
VILANDE_VAT_ACCOUNTS: Final[frozenset[str]] = frozenset({"2618", "2628", "2638", "2648"})

_DECLARATION_VAT_ACCOUNT = js_re(r"^26[1-4]\d$")


def is_declaration_vat_account(account_number: str) -> bool:
  """isDeclarationVatAccount: the BAS moms accounts proper, the range a momsdeklaration ruta reads: utgående moms
  2610-2639 and ingående moms 2640-2649, less the vilande accounts. The rest of 26xx is the redovisningskonto
  (2650-2659), punktskatter (2660-2669) and OSS (2670-2679), which no ruta of the Swedish declaration reads. An account in
  this range that is neither in VAT_ACCOUNT_TABLE nor given a momsruta of the company's own carries moms the declaration
  leaves out (VAT_ACCOUNT_WITHOUT_RUTA): typically 2617/2627/2637 or 2643/2644 from a chart that predates BAS 2026."""
  return _DECLARATION_VAT_ACCOUNT.search(account_number) is not None and account_number not in VILANDE_VAT_ACCOUNTS


type BookingVatRole = Literal["reverse_charge", "standard_25", "reduced_12", "reduced_6", "input", "other_vat", "not_vat"]

_BOOKING_REVERSE_CHARGE_ACCOUNTS = frozenset({"2614", "2615", "2624", "2625", "2634", "2635", "2645", "2647"})
_ROLE_BY_RANGE: tuple[tuple[str, BookingVatRole], ...] = (("261", "standard_25"), ("262", "reduced_12"), ("263", "reduced_6"), ("264", "input"))
_FOUR_DIGITS = js_re(r"^\d{4}$")


def booking_vat_role(account_number: str) -> BookingVatRole:
  """bookingVatRole: what a line on this account says about a booking's VAT, as booking review rules read it
  (vatClassesFromLines, accounted#130; mirrored in SQL by public.booking_review_vat_classes, migration 20261031150000):
  omvänd betalningsskyldighet or import of goods (the utgående accounts per rate and the two reverse-charge ingående
  accounts), utgående moms per rate, other ingående moms (its rate read off the amounts), another 26xx account, or no VAT
  account at all."""
  if account_number in _BOOKING_REVERSE_CHARGE_ACCOUNTS:
    return "reverse_charge"
  if _FOUR_DIGITS.search(account_number):
    for prefix, role in _ROLE_BY_RANGE:
      if account_number.startswith(prefix):
        return role
  return "other_vat" if account_number.startswith("26") else "not_vat"
