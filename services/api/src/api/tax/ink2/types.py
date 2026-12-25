"""The shapes, field codes and labels of the INK2 declaration. Port of src/lib/reports/ink2/types.ts, ported early by
tax.api.01.

The three blankett sections are dicts keyed by SRU field code, as the wire carries them:
- ink2 (huvudblankett): 7011/7012 räkenskapsår (YYYYMMDD), 7104 1.1 överskott, 7114 1.2 underskott, 7132 1.4 underlag för
  särskild löneskatt, 7133 1.5 negativt underlag.
- ink2r (räkenskapsschema): INK2R_RUTA_LABELS names every field.
- ink2s (skattemässiga justeringar): 7650 4.1 vinst, 7750 4.2 förlust, 7651 4.3a skatt, 7652 4.3b nedskrivning av
  finansiella tillgångar, 7653 4.3c andra ej avdragsgilla kostnader, 7753 4.5b utdelning, 7754 4.5c andra ej
  skattepliktiga intäkter, 7654 4.6a schablonintäkt, 7673 4.6d uppräknat belopp, 7666/7765 4.9 (+/-) byggnader, 7763
  4.14a outnyttjat underskott, 7670 4.15 överskott, 7770 4.16 underskott.

Every amount on the form is hela kronor, an int here.
"""

from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from api.companies.entity_type import EntityType


class INK2CompanyInfo(TypedDict):
  companyName: str
  orgNumber: str | None
  entityType: EntityType
  addressLine1: str | None
  postalCode: str | None
  city: str | None
  email: str | None


class INK2FiscalYear(TypedDict):
  id: str
  name: str
  start: str
  end: str
  isClosed: bool


class BreakdownAccount(TypedDict):
  accountNumber: str
  accountName: str
  amount: int


class BreakdownPost(TypedDict):
  accounts: list[BreakdownAccount]
  total: int


class INK2Totals(TypedDict):
  totalAssets: int
  totalEquityLiabilities: int
  operatingResult: int
  # Årets resultat: after bokslutsdispositioner and skatt.
  aretsResultat: int


class INK2Declaration(TypedDict):
  fiscalYear: INK2FiscalYear
  ink2: dict[str, Any]
  ink2r: dict[str, int]
  ink2s: dict[str, Any]
  breakdown: dict[str, BreakdownPost]
  totals: INK2Totals
  companyInfo: INK2CompanyInfo
  warnings: list[str]
  # Why the SRU file is refused: the form does not tie to the books (an account without an SRU field, a balance sheet off
  # by more than the truncation, a closed year whose declared result is not 2099). Empty when it can be filed; each text is
  # also in warnings.
  sruBlockers: list[str]


class SRUSubmission(TypedDict):
  infoSru: str
  blanketterSru: str
  generatedAt: str


def _rows(section: Mapping[str, Any], rows: Sequence[tuple[str, str | None, str]]) -> list[dict[str, Any]]:
  """The rows with an amount, as the form names them (Skatteverket's labels, Swedish in every locale)."""
  return [{"field": field, **({"code": code} if code else {}), "label": label, "amount": section[field]} for field, code, label in rows if section[field] > 0]


def ink2s_building_rows(ink2s: Mapping[str, Any]) -> list[dict[str, Any]]:
  """INK2S 4.9: the book depreciation on fast egendom against the tax plan, filed net."""
  label = "Skattemässig justering för avskrivning på byggnader och annan fast egendom"
  return _rows(ink2s, [("7666", None, f"{label} (+)"), ("7765", None, f"{label} (-)")])


def ink2s_schablonintakt_rows(ink2s: Mapping[str, Any]) -> list[dict[str, Any]]:
  """INK2S 4.6a; empty when there is no schablonintäkt to show."""
  return _rows(ink2s, [("7654", None, "Beräknad schablonintäkt på periodiseringsfonder vid beskattningsårets ingång")])


def ink2s_split_adjustment_rows(ink2s: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The INK2S rows filed beside the catch-alls 4.3c and 4.5c, and the 4.6d uppräkning."""
  return _rows(
    ink2s,
    [
      ("7652", "4.3b", "Nedskrivning av finansiella tillgångar"),
      ("7753", "4.5b", "Utdelning"),
      ("7673", "4.6d", "Uppräknat belopp vid återföring av periodiseringsfond"),
    ],
  )


def ink2_pension_tax_rows(ink2: Mapping[str, Any]) -> list[dict[str, Any]]:
  """INK2 page 1, points 1.4 and 1.5."""
  return _rows(
    ink2,
    [
      ("7132", "1.4", "Underlag för särskild löneskatt på pensionskostnader"),
      ("7133", "1.5", "Negativt underlag för särskild löneskatt på pensionskostnader"),
    ],
  )


INK2R_ASSET_CODES: tuple[str, ...] = (
  "7201",
  "7202",
  "7214",
  "7215",
  "7216",
  "7217",
  "7230",
  "7231",
  "7233",
  "7232",
  "7234",
  "7235",
  "7241",
  "7242",
  "7243",
  "7244",
  "7245",
  "7246",
  "7251",
  "7252",
  "7261",
  "7262",
  "7263",
  "7270",
  "7271",
  "7281",
)
INK2R_EQUITY_LIABILITY_CODES: tuple[str, ...] = (
  "7301",
  "7302",
  "7321",
  "7322",
  "7323",
  "7331",
  "7332",
  "7333",
  "7350",
  "7351",
  "7352",
  "7353",
  "7354",
  "7360",
  "7361",
  "7362",
  "7363",
  "7364",
  "7365",
  "7366",
  "7367",
  "7369",
  "7368",
  "7370",
)
INK2R_INCOME_CODES: tuple[str, ...] = (
  "7410",
  "7411",
  "7510",
  "7412",
  "7413",
  "7511",
  "7512",
  "7513",
  "7514",
  "7515",
  "7516",
  "7517",
  "7414",
  "7518",
  "7415",
  "7519",
  "7423",
  "7530",
  "7416",
  "7520",
  "7417",
  "7521",
  "7522",
  "7524",
  "7419",
  "7420",
  "7525",
  "7421",
  "7526",
  "7422",
  "7527",
  "7528",
  "7450",
  "7550",
)

# INK2R rows with a plus box and a minus box, (positive, negative). The engine orients each post so positive means income;
# when the net comes out negative the absolute value is filed in the minus-box field instead (BAS kopplingstabell "Om
# netto -").
INK2R_SIGN_TWINS: tuple[tuple[str, str], ...] = (
  ("7411", "7510"),
  ("7414", "7518"),
  ("7415", "7519"),
  ("7423", "7530"),
  ("7416", "7520"),
  ("7420", "7525"),
  ("7421", "7526"),
  ("7422", "7527"),
)

INK2R_RUTA_LABELS: dict[str, str] = {
  "7201": "Koncessioner, patent, licenser, varumärken, goodwill",
  "7202": "Förskott immateriella anläggningstillgångar",
  "7214": "Byggnader och mark",
  "7215": "Maskiner och inventarier",
  "7216": "Förbättringsutgifter på annans fastighet",
  "7217": "Pågående nyanläggningar och förskott",
  "7230": "Andelar i koncernföretag",
  "7231": "Andelar i intresseföretag",
  "7233": "Ägarintressen i övriga företag",
  "7232": "Fordringar koncern-/intresseföretag",
  "7234": "Lån till delägare eller närstående",
  "7235": "Övriga långfristiga fordringar",
  "7241": "Råvaror och förnödenheter",
  "7242": "Varor under tillverkning",
  "7243": "Färdiga varor och handelsvaror",
  "7244": "Övriga lagertillgångar",
  "7245": "Pågående arbeten för annans räkning",
  "7246": "Förskott till leverantörer",
  "7251": "Kundfordringar",
  "7252": "Fordringar koncern/intresse (kortfristiga)",
  "7261": "Övriga fordringar",
  "7262": "Upparbetad men ej fakturerad intäkt",
  "7263": "Förutbetalda kostnader och upplupna intäkter",
  "7270": "Andelar i koncernföretag (kortfristiga)",
  "7271": "Övriga kortfristiga placeringar",
  "7281": "Kassa, bank och redovisningsmedel",
  "7301": "Bundet eget kapital",
  "7302": "Fritt eget kapital",
  "7321": "Periodiseringsfonder",
  "7322": "Ackumulerade överavskrivningar",
  "7323": "Övriga obeskattade reserver",
  "7331": "Pensionsavsättningar (tryggandelagen)",
  "7332": "Övriga pensionsavsättningar",
  "7333": "Övriga avsättningar",
  "7350": "Obligationslån",
  "7351": "Checkräkningskredit (långfristig)",
  "7352": "Övriga skulder kreditinstitut (långfristiga)",
  "7353": "Skulder koncern/intresse (långfristiga)",
  "7354": "Övriga skulder (långfristiga)",
  "7360": "Checkräkningskredit (kortfristig)",
  "7361": "Övriga skulder kreditinstitut (kortfristiga)",
  "7362": "Förskott från kunder",
  "7363": "Pågående arbeten (skuldsida)",
  "7364": "Fakturerad men ej upparbetad intäkt",
  "7365": "Leverantörsskulder",
  "7366": "Växelskulder",
  "7367": "Skulder koncern/intresse (kortfristiga)",
  "7369": "Övriga skulder (kortfristiga)",
  "7368": "Skatteskulder",
  "7370": "Upplupna kostnader och förutbetalda intäkter",
  "7410": "Nettoomsättning",
  "7411": "Förändring av lager",
  "7510": "Förändring av lager (minskning)",
  "7412": "Aktiverat arbete för egen räkning",
  "7413": "Övriga rörelseintäkter",
  "7511": "Råvaror och förnödenheter",
  "7512": "Handelsvaror",
  "7513": "Övriga externa kostnader",
  "7514": "Personalkostnader",
  "7515": "Av- och nedskrivningar",
  "7516": "Nedskrivningar omsättningstillgångar",
  "7517": "Övriga rörelsekostnader",
  "7414": "Resultat andelar koncernföretag",
  "7518": "Resultat från andelar i koncernföretag (negativt)",
  "7415": "Resultat andelar intresseföretag",
  "7519": "Resultat från andelar i intresseföretag (negativt)",
  "7423": "Resultat övriga ägarintresse",
  "7530": "Resultat från övriga företag med ägarintresse (negativt)",
  "7416": "Övriga finansiella anläggningstillgångar",
  "7520": "Resultat från övriga finansiella anläggningstillgångar (negativt)",
  "7417": "Ränteintäkter",
  "7521": "Nedskrivningar finansiella anläggningstillgångar",
  "7522": "Räntekostnader",
  "7524": "Lämnade koncernbidrag",
  "7419": "Mottagna koncernbidrag",
  "7420": "Återföring av periodiseringsfond",
  "7525": "Avsättning till periodiseringsfond",
  "7421": "Förändring av överavskrivningar",
  "7526": "Förändring av överavskrivningar (negativt)",
  "7422": "Övriga bokslutsdispositioner",
  "7527": "Övriga bokslutsdispositioner (negativt)",
  "7528": "Skatt på årets resultat",
  "7450": "Årets resultat (vinst)",
  "7550": "Årets resultat (förlust)",
}
