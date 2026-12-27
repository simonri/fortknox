"""The uppställningsform of BFNAR 2010:1 bilaga 2 (förenklat årsbokslut for ideella föreningar and registrerade trossamfund), as
data: rubriker, posts and summeringsrader in the order BFN prints them (src/lib/bokslut/forenklat-arsbokslut/bilaga2.ts). An
editorial change from BFN is an edit here, not in the engine or the PDF.

Source: BFN, "Ideella föreningar och registrerade trossamfund som upprättar förenklat årsbokslut", consolidated vägledning
updated 2024-12-13, bilaga 2 (as amended by BFNAR 2024:6), and the commentary to chapter 5 (pp. 32-33):

- rubriker keep their names; posts and summeringsrader may be renamed to describe their content better (5.1), and the
  defaults below are BFN's;
- a rubrik, post or summeringsrad with nothing to report may be left out;
- no rubrik, post or summeringsrad may be added and no posts merged;
- comparatives for every post and summeringsrad (5.2).

Amounts follow BFN's example 5-2: in the resultaträkning an income is positive and a cost negative (credit minus debit), so
every summeringsrad is a plain sum; in the balansräkning assets, eget kapital, obeskattade reserver and skulder are each
positive on their own side."""

from dataclasses import dataclass
from typing import ClassVar, Literal

type ResultatPost = Literal[
  "medlemsavgifter",
  "gavorOchBidrag",
  "ovrigaVerksamhetsintakter",
  "forsaljningsintakter",
  "ovrigaIntakter",
  "verksamhetskostnader",
  "forsaljningskostnader",
  "ovrigaExternaKostnader",
  "personalkostnader",
  "avOchNedskrivningar",
  "ovrigaKostnader",
  "finansiellaIntakter",
  "finansiellaKostnader",
  "bokslutsdispositioner",
  "skatt",
]

type BalansPost = Literal[
  "immateriellaAnlaggningstillgangar",
  "byggnaderOchMark",
  "inventarier",
  "varulager",
  "kundfordringar",
  "ovrigaFordringar",
  "finansiellaPlaceringar",
  "kassaOchBank",
  "balanseradeOverUnderskott",
  "aretsOverUnderskott",
  "obeskattadeReserver",
  "laneskulder",
  "leverantorsskulder",
  "skatteskulder",
  "ovrigaSkulder",
]

type K1Post = ResultatPost | BalansPost

type ResultatSumma = Literal[
  "summaIntakter",
  "summaKostnader",
  "verksamhetensOverUnderskott",
  "overUnderskottEfterFinansiellaPoster",
  "aretsOverUnderskottResultat",
]

type BalansSumma = Literal[
  "summaTillgangar",
  "summaEgetKapital",
  "summaSkulder",
  "summaEgetKapitalOchSkulder",
]

type K1Summa = ResultatSumma | BalansSumma


@dataclass(frozen=True, slots=True)
class Rubrik:
  kind: ClassVar[Literal["rubrik"]] = "rubrik"
  key: str
  label: str


@dataclass(frozen=True, slots=True)
class Post:
  kind: ClassVar[Literal["post"]] = "post"
  key: K1Post
  label: str


@dataclass(frozen=True, slots=True)
class Summa:
  kind: ClassVar[Literal["summa"]] = "summa"
  key: K1Summa
  label: str
  # The posts and earlier summeringsrader this row adds up.
  terms: tuple[K1Post | K1Summa, ...]
  # Printed whatever the figures: the statement's closing line. Other summeringsrader are left out when no post they add is
  # printed.
  always: bool = False


type K1LayoutRow = Rubrik | Post | Summa

# Bilaga 2, Resultaträkning.
RESULTATRAKNING_LAYOUT: tuple[K1LayoutRow, ...] = (
  Rubrik("intakter", "Intäkter"),
  Post("medlemsavgifter", "Medlemsavgifter"),
  Post("gavorOchBidrag", "Gåvor och bidrag"),
  Post("ovrigaVerksamhetsintakter", "Övriga verksamhetsintäkter"),
  Post("forsaljningsintakter", "Försäljningsintäkter"),
  Post("ovrigaIntakter", "Övriga intäkter"),
  Summa("summaIntakter", "Summa intäkter", ("medlemsavgifter", "gavorOchBidrag", "ovrigaVerksamhetsintakter", "forsaljningsintakter", "ovrigaIntakter")),
  Rubrik("kostnader", "Kostnader"),
  Post("verksamhetskostnader", "Verksamhetskostnader"),
  Post("forsaljningskostnader", "Försäljningskostnader"),
  Post("ovrigaExternaKostnader", "Övriga externa kostnader"),
  Post("personalkostnader", "Personalkostnader"),
  Post("avOchNedskrivningar", "Av- och nedskrivningar av materiella och immateriella anläggningstillgångar"),
  Post("ovrigaKostnader", "Övriga kostnader"),
  Summa(
    "summaKostnader",
    "Summa kostnader",
    ("verksamhetskostnader", "forsaljningskostnader", "ovrigaExternaKostnader", "personalkostnader", "avOchNedskrivningar", "ovrigaKostnader"),
  ),
  Summa("verksamhetensOverUnderskott", "Verksamhetens över-/underskott", ("summaIntakter", "summaKostnader")),
  Post("finansiellaIntakter", "Finansiella intäkter"),
  Post("finansiellaKostnader", "Finansiella kostnader"),
  Summa(
    "overUnderskottEfterFinansiellaPoster",
    "Över-/underskott efter finansiella poster",
    ("verksamhetensOverUnderskott", "finansiellaIntakter", "finansiellaKostnader"),
  ),
  Post("bokslutsdispositioner", "Bokslutsdispositioner"),
  Post("skatt", "Skatt"),
  Summa("aretsOverUnderskottResultat", "Årets över-/underskott", ("overUnderskottEfterFinansiellaPoster", "bokslutsdispositioner", "skatt"), always=True),
)

# Bilaga 2, Balansräkning.
BALANSRAKNING_LAYOUT: tuple[K1LayoutRow, ...] = (
  Rubrik("tillgangar", "Tillgångar"),
  Post("immateriellaAnlaggningstillgangar", "Immateriella anläggningstillgångar"),
  Post("byggnaderOchMark", "Byggnader och mark"),
  Post("inventarier", "Inventarier"),
  Post("varulager", "Varulager"),
  Post("kundfordringar", "Kundfordringar"),
  Post("ovrigaFordringar", "Övriga fordringar"),
  Post("finansiellaPlaceringar", "Finansiella placeringar"),
  Post("kassaOchBank", "Kassa och bank"),
  Summa(
    "summaTillgangar",
    "Summa tillgångar",
    (
      "immateriellaAnlaggningstillgangar",
      "byggnaderOchMark",
      "inventarier",
      "varulager",
      "kundfordringar",
      "ovrigaFordringar",
      "finansiellaPlaceringar",
      "kassaOchBank",
    ),
    always=True,
  ),
  Rubrik("egetKapital", "Eget kapital"),
  Post("balanseradeOverUnderskott", "Balanserade över-/underskott"),
  Post("aretsOverUnderskott", "Årets över-/underskott"),
  Summa("summaEgetKapital", "Summa eget kapital", ("balanseradeOverUnderskott", "aretsOverUnderskott")),
  Post("obeskattadeReserver", "Obeskattade reserver"),
  Rubrik("skulder", "Skulder"),
  Post("laneskulder", "Låneskulder"),
  Post("leverantorsskulder", "Leverantörsskulder"),
  Post("skatteskulder", "Skatteskulder"),
  Post("ovrigaSkulder", "Övriga skulder"),
  Summa("summaSkulder", "Summa skulder", ("laneskulder", "leverantorsskulder", "skatteskulder", "ovrigaSkulder")),
  Summa("summaEgetKapitalOchSkulder", "Summa eget kapital och skulder", ("summaEgetKapital", "obeskattadeReserver", "summaSkulder"), always=True),
)

# Posts on the debit side of the balansräkning: shown as debit minus credit.
ASSET_POSTS: frozenset[str] = frozenset(
  {
    "immateriellaAnlaggningstillgangar",
    "byggnaderOchMark",
    "inventarier",
    "varulager",
    "kundfordringar",
    "ovrigaFordringar",
    "finansiellaPlaceringar",
    "kassaOchBank",
  }
)
