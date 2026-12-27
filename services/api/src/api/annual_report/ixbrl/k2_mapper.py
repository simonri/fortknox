"""BAS trial balance to K2 risbs concept amounts (src/lib/bokslut/ixbrl/k2-mapper.ts).

Maps account-level closing balances (current and previous fiscal year) onto the K2 AB `risbs` uppställningsform (full
kostnadsslagsindelad resultaträkning and full balansräkning). Account ranges follow BAS 2025/2026 as shipped in
api.accounts.bas_data and are cross-checked against the INK2R mappings (same ÅRL structure, coarser posts).

Sign conventions: every produced amount is oriented to the concept's natural balance: credit-balance concepts are positive
when the underlying accounts carry a net credit; debit concepts positive on net debit. The document layer adds
presentational minuses for cost rows and `sign="-"` for genuinely deviating values (TA 2.10.6).
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from typing import Literal

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.annual_report.ixbrl.whole_kronor import round_whole
from api.annual_report.trial_balance import TrialBalancePair, TrialBalanceRow, amount, net
from api.companies.entity_type import EntityType, is_entity_type, supports_member_capital
from api.money import Number, equal_ore, is_zero_ore, js_math_round, round_ore, sum_ore, to_double
from api.reports.income_definitions import AKTIVERAT_ARBETE_RANGES, NETTOOMSATTNING_RANGES, OVRIGA_RORELSEINTAKTER_RANGES, AccountRange
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES, SignReclassificationId, SignReclassificationRule, is_in_ranges

type Balance = Literal["debit", "credit"]
type YearField = Literal["current", "previous"]

_ZERO = Decimal(0)
_YEARS: tuple[YearField, YearField] = ("current", "previous")


@dataclass(frozen=True)
class ConceptAmount:
  current: Decimal
  # None without a comparison year.
  previous: Decimal | None = None

  def of(self, year: YearField) -> Decimal | None:
    return self.current if year == "current" else self.previous

  def with_year(self, year: YearField, value: Decimal) -> "ConceptAmount":
    return replace(self, **{year: value})


type ConceptAmounts = dict[str, ConceptAmount]


@dataclass(frozen=True)
class PostMapping:
  concept: str
  # Orientation of the produced amount.
  balance: Balance
  ranges: tuple[AccountRange, ...]


_r = AccountRange

# Resultaträkning: kostnadsslagsindelad (risbs), in uppställningsform order.
K2_RR_MAPPINGS: tuple[PostMapping, ...] = (
  PostMapping("Nettoomsattning", "credit", NETTOOMSATTNING_RANGES),
  # Lagerförändring for own production + pågående arbeten. Changes in
  # råvarulager (4910-4929) belong to RavarorFornodenheterKostnader and
  # handelsvaror (4960-4969) and värdepapper held as handelsvaror
  # (4980-4989) to HandelsvarorKostnader per K2 RR.
  PostMapping(
    "ForandringLagerProdukterIArbeteFardigaVarorPagaendeArbetenAnnansRakning", "credit", (_r("4930", "4959"), _r("4970", "4979"), _r("4990", "4999"))
  ),
  PostMapping("AktiveratArbeteEgenRakning", "credit", AKTIVERAT_ARBETE_RANGES),
  PostMapping("OvrigaRorelseintakter", "credit", OVRIGA_RORELSEINTAKTER_RANGES),
  # Class 4 split as BAS 2026 (bas.se BAS_kontoplan_2026_v2) tags the groups:
  # 40 "Inköp av handelsvaror", 42 "Sålda handelsvaror VMB" and 498x
  # "(Handelsvaror)" are handelsvaror; 43-48 carry "(Råvaror och
  # förnödenheter)", 46 tjänster, underentreprenader och legoarbeten included.
  PostMapping("RavarorFornodenheterKostnader", "debit", (_r("4300", "4899"), _r("4910", "4929"))),
  PostMapping("HandelsvarorKostnader", "debit", (_r("4000", "4299"), _r("4960", "4969"), _r("4980", "4989"))),
  PostMapping("OvrigaExternaKostnader", "debit", (_r("5000", "6999"),)),
  PostMapping("Personalkostnader", "debit", (_r("7000", "7699"),)),
  # 7710-7733 are nedskrivningar of anläggningstillgångar and 7760-7789
  # their återföringar (credit-normal, netted within the line); only
  # 774x/779x concern omsättningstillgångar. Intervals follow the official
  # BAS kopplingstabell for INK2R 3.9/3.10 (fältkod 7515: 7700-7739,
  # 7750-7789, 7800-7899; fältkod 7516: 774x, 779x).
  PostMapping("AvskrivningarNedskrivningarMateriellaImmateriellaAnlaggningstillgangar", "debit", (_r("7700", "7739"), _r("7750", "7789"), _r("7800", "7899"))),
  PostMapping("NedskrivningarOmsattningstillgangarUtoverNormalaNedskrivningar", "debit", (_r("7740", "7749"), _r("7790", "7799"))),
  PostMapping("OvrigaRorelsekostnader", "debit", (_r("7900", "7999"),)),
  # Finansiella poster follow the BAS kopplingstabell for INK2R 3.12-3.18
  # (fältkoder 7414, 7415, 7423, 7416, 7417, 7521, 7522), the same ÅRL rows.
  # The "resultat från ..." concepts are "exklusive nedskrivningar" in the
  # taxonomy: every x070-x089 nedskrivning/återföring account belongs to
  # NedskrivningarFinansiellaAnlaggningstillgangarKortfristigaPlaceringar.
  # 82xx is "andra företag" (övriga finansiella anläggningstillgångar); the
  # ägarintresse row only draws the four 81xx ägarintresse accounts.
  PostMapping("ResultatAndelarKoncernforetag", "credit", (_r("8000", "8069"), _r("8090", "8099"))),
  PostMapping(
    "ResultatAndelarIntresseforetagGemensamtStyrda",
    "credit",
    (_r("8100", "8112"), _r("8114", "8117"), _r("8119", "8122"), _r("8124", "8132"), _r("8134", "8169"), _r("8190", "8199")),
  ),
  PostMapping("ResultatOvrigaforetagAgarintresse", "credit", (_r("8113", "8113"), _r("8118", "8118"), _r("8123", "8123"), _r("8133", "8133"))),
  PostMapping("ResultatOvrigaFinansiellaAnlaggningstillgangar", "credit", (_r("8200", "8269"), _r("8290", "8299"))),
  PostMapping("OvrigaRanteintakterLiknandeResultatposter", "credit", (_r("8300", "8369"), _r("8390", "8399"))),
  # 85xx is not a BAS range; kept so custom 85xx accounts keep their row.
  PostMapping(
    "NedskrivningarFinansiellaAnlaggningstillgangarKortfristigaPlaceringar",
    "debit",
    (_r("8070", "8089"), _r("8170", "8189"), _r("8270", "8289"), _r("8370", "8389"), _r("8500", "8599")),
  ),
  PostMapping("RantekostnaderLiknandeResultatposter", "debit", (_r("8400", "8499"),)),
  PostMapping("ErhallnaKoncernbidrag", "credit", (_r("8820", "8829"),)),
  PostMapping("LamnadeKoncernbidrag", "debit", (_r("8830", "8839"),)),
  PostMapping("ForandringPeriodiseringsfond", "credit", (_r("8810", "8819"),)),
  PostMapping("ForandringOveravskrivningar", "credit", (_r("8850", "8859"),)),
  PostMapping("OvrigaBokslutsdispositioner", "credit", (_r("8840", "8849"), _r("8860", "8899"))),
  PostMapping("SkattAretsResultat", "debit", (_r("8900", "8949"),)),
  PostMapping("OvrigaSkatter", "debit", (_r("8950", "8989"),)),
)

# Balansräkning: full (risbs), in uppställningsform order.
K2_BR_MAPPINGS: tuple[PostMapping, ...] = (
  PostMapping("TecknatEjInbetaltKapital", "debit", (_r("1690", "1699"),)),
  # Immateriella anläggningstillgångar
  PostMapping("KoncessionerPatentLicenserVarumarkenLiknandeRattigheter", "debit", (_r("1000", "1059"), _r("1090", "1099"))),
  PostMapping("HyresratterLiknandeRattigheter", "debit", (_r("1060", "1069"),)),
  PostMapping("Goodwill", "debit", (_r("1070", "1079"),)),
  PostMapping("ForskottImmateriellaAnlaggningstillgangar", "debit", (_r("1080", "1089"),)),
  # Materiella anläggningstillgångar
  PostMapping("ByggnaderMark", "debit", (_r("1100", "1119"), _r("1130", "1179"), _r("1190", "1199"))),
  PostMapping("MaskinerAndraTekniskaAnlaggningar", "debit", (_r("1210", "1219"),)),
  PostMapping("InventarierVerktygInstallationer", "debit", (_r("1220", "1279"),)),
  PostMapping("ForbattringsutgifterAnnansFastighet", "debit", (_r("1120", "1129"),)),
  PostMapping("OvrigaMateriellaAnlaggningstillgangar", "debit", (_r("1290", "1299"),)),
  PostMapping("PagaendeNyanlaggningarForskottMateriellaAnlaggningstillgangar", "debit", (_r("1180", "1189"), _r("1280", "1289"))),
  # Finansiella anläggningstillgångar
  PostMapping("AndelarKoncernforetag", "debit", (_r("1310", "1319"),)),
  PostMapping("FordringarKoncernforetagLangfristiga", "debit", (_r("1320", "1329"),)),
  PostMapping("AndelarIntresseforetagGemensamtStyrdaForetag", "debit", (_r("1330", "1335"), _r("1338", "1339"))),
  PostMapping("FordringarIntresseforetagGemensamtStyrdaForetagLangfristiga", "debit", (_r("1340", "1345"), _r("1348", "1349"))),
  PostMapping("AgarintressenOvrigaForetag", "debit", (_r("1336", "1337"),)),
  PostMapping("FordringarOvrigaForetagAgarintresseLangfristiga", "debit", (_r("1346", "1347"),)),
  PostMapping("AndraLangfristigaVardepappersinnehav", "debit", (_r("1350", "1359"),)),
  PostMapping("LanDelagareNarstaende", "debit", (_r("1360", "1369"),)),
  # 138x is BAS "Andra långfristiga fordringar" (reversfordringar,
  # depositioner, kapitalförsäkring, kontraktsfordringar, 1389 its
  # nedskrivningar). K2 kapitel 11 lists "värde av kapitalförsäkring" under
  # the post Andra långfristiga fordringar, and INK2R 2.12 (SRU 7235) takes
  # 137x and 138x together. It used to land in AndraLangfristigaVardepappersinnehav.
  PostMapping("AndraLangfristigaFordringar", "debit", (_r("1370", "1379"), _r("1380", "1389"), _r("1390", "1399"))),
  # Varulager m.m.
  PostMapping("LagerRavarorFornodenheter", "debit", (_r("1400", "1439"),)),
  PostMapping("LagerVarorUnderTillverkning", "debit", (_r("1440", "1449"),)),
  PostMapping("LagerFardigaVarorHandelsvaror", "debit", (_r("1450", "1469"),)),
  PostMapping("PagaendeArbetenAnnansRakningOmsattningstillgangar", "debit", (_r("1470", "1479"),)),
  PostMapping("ForskottTillLeverantorer", "debit", (_r("1480", "1489"),)),
  PostMapping("OvrigaLagertillgangar", "debit", (_r("1490", "1499"),)),
  # Kortfristiga fordringar
  PostMapping("Kundfordringar", "debit", (_r("1500", "1559"), _r("1590", "1599"))),
  PostMapping("FordringarKoncernforetagKortfristiga", "debit", (_r("1560", "1569"), _r("1660", "1669"))),
  PostMapping("FordringarIntresseforetagGemensamtStyrdaForetagKortfristiga", "debit", (_r("1570", "1572"), _r("1670", "1672"))),
  PostMapping("FordringarOvrigaforetagAgarintresseKortfristiga", "debit", (_r("1573", "1579"), _r("1673", "1679"))),
  PostMapping("OvrigaFordringarKortfristiga", "debit", (_r("1580", "1589"), _r("1600", "1619"), _r("1630", "1659"), _r("1680", "1689"))),
  PostMapping("UpparbetadEjFaktureradIntakt", "debit", (_r("1620", "1629"),)),
  PostMapping("ForutbetaldaKostnaderUpplupnaIntakter", "debit", (_r("1700", "1799"),)),
  # Kortfristiga placeringar
  PostMapping("AndelarKoncernforetagKortfristiga", "debit", (_r("1860", "1869"),)),
  PostMapping("OvrigaKortfristigaPlaceringar", "debit", (_r("1800", "1859"), _r("1870", "1899"))),
  # Kassa och bank
  PostMapping("KassaBankExklRedovisningsmedel", "debit", (_r("1900", "1989"),)),
  PostMapping("Redovisningsmedel", "debit", (_r("1990", "1999"),)),
  # Eget kapital
  PostMapping("Aktiekapital", "credit", (_r("2080", "2081"),)),
  PostMapping("EjRegistreratAktiekapital", "credit", (_r("2082", "2082"),)),
  PostMapping("OverkursfondBunden", "credit", (_r("2087", "2087"),)),
  PostMapping("Uppskrivningsfond", "credit", (_r("2085", "2085"),)),
  # 2083/2084 (medlems-/förlagsinsatser) and 2088/2089 (övriga bundna fonder)
  # lack own risbs posts for AB: closest bundet-EK post is Reservfond; the
  # mapper flags them for review when present.
  PostMapping("Reservfond", "credit", (_r("2083", "2084"), _r("2086", "2086"), _r("2088", "2089"))),
  PostMapping("Overkursfond", "credit", (_r("2097", "2097"),)),
  PostMapping("BalanseratResultat", "credit", (_r("2090", "2096"), _r("2098", "2098"))),
  PostMapping("AretsResultatEgetKapital", "credit", (_r("2099", "2099"),)),
  # Obeskattade reserver
  PostMapping("Periodiseringsfonder", "credit", (_r("2100", "2129"),)),
  PostMapping("AckumuleradeOveravskrivningar", "credit", (_r("2150", "2159"),)),
  PostMapping("OvrigaObeskattadeReserver", "credit", (_r("2130", "2149"), _r("2160", "2199"))),
  # Avsättningar
  PostMapping("AvsattningarPensionerLiknandeForpliktelserEnligtLag", "credit", (_r("2210", "2219"),)),
  PostMapping("OvrigaAvsattningarPensionerLiknandeForpliktelser", "credit", (_r("2220", "2229"),)),
  PostMapping("OvrigaAvsattningar", "credit", (_r("2230", "2299"),)),
  # Långfristiga skulder
  PostMapping("Obligationslan", "credit", (_r("2300", "2329"),)),
  PostMapping("CheckrakningskreditLangfristig", "credit", (_r("2330", "2339"),)),
  PostMapping("OvrigaLangfristigaSkulderKreditinstitut", "credit", (_r("2340", "2359"),)),
  PostMapping("SkulderKoncernforetagLangfristiga", "credit", (_r("2360", "2369"),)),
  PostMapping("SkulderIntresseforetagGemensamtStyrdaForetagLangfristiga", "credit", (_r("2370", "2372"),)),
  PostMapping("SkulderOvrigaForetagAgarintresseLangfristiga", "credit", (_r("2373", "2379"),)),
  PostMapping("OvrigaLangfristigaSkulder", "credit", (_r("2380", "2399"),)),
  # Kortfristiga skulder: ranges per BAS 2025/2026 as shipped in
  # lib/bookkeeping/bas-data/class-2-equity-liabilities.ts (2410 = andra
  # kortfristiga låneskulder, 2420 = förskott från kunder, 2430 = pågående
  # arbeten, 2450 = fakturerad ej upparbetad, 2460 = koncern, 2470 =
  # intresse/gem styrda/ägarintresse, 2480 = kontokredit, 2492 = växelskulder).
  PostMapping("ForskottFranKunder", "credit", (_r("2420", "2429"),)),
  PostMapping("CheckrakningskreditKortfristig", "credit", (_r("2480", "2489"),)),
  PostMapping("OvrigaKortfristigaSkulderKreditinstitut", "credit", (_r("2410", "2419"),)),
  PostMapping("PagaendeArbetenAnnansRakningKortfristigaSkulder", "credit", (_r("2430", "2439"),)),
  PostMapping("FaktureradEjUpparbetadIntakt", "credit", (_r("2450", "2459"),)),
  PostMapping("Leverantorsskulder", "credit", (_r("2440", "2449"),)),
  PostMapping("Vaxelskulder", "credit", (_r("2492", "2492"),)),
  PostMapping("SkulderKoncernforetagKortfristiga", "credit", (_r("2460", "2469"),)),
  PostMapping("SkulderIntresseforetagGemensamtStyrdaForetagKortfristiga", "credit", (_r("2470", "2472"),)),
  PostMapping("SkulderOvrigaForetagAgarintresseKortfristiga", "credit", (_r("2473", "2479"),)),
  PostMapping("Skatteskulder", "credit", (_r("2500", "2599"),)),
  PostMapping("OvrigaKortfristigaSkulder", "credit", (_r("2400", "2409"), _r("2490", "2491"), _r("2493", "2499"), _r("2600", "2899"))),
  PostMapping("UpplupnaKostnaderForutbetaldaIntakter", "credit", (_r("2900", "2999"),)),
)

# The BR posts each subtotal adds up, in uppställningsform order: the one definition of which post belongs under which
# heading. _compute_totals sums exactly these lists for the årsredovisning, and the Balansrapport groups its accounts by
# them (k2_br_section_for_account), so the two reports cannot place an account differently. Both equity tables share it:
# the förening posts (Medlemsinsatser, Forlagsinsatser) sit in bundet eget kapital next to the aktiebolag ones. The keys
# are Accounted's: the Balansrapport returns them (BalansrapportSection.key).
BR_SECTION_CONCEPTS: dict[str, tuple[str, ...]] = {
  "tecknatEjInbetaltKapital": ("TecknatEjInbetaltKapital",),
  "immateriellaAnlaggningstillgangar": (
    "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter",
    "HyresratterLiknandeRattigheter",
    "Goodwill",
    "ForskottImmateriellaAnlaggningstillgangar",
  ),
  "materiellaAnlaggningstillgangar": (
    "ByggnaderMark",
    "MaskinerAndraTekniskaAnlaggningar",
    "InventarierVerktygInstallationer",
    "ForbattringsutgifterAnnansFastighet",
    "OvrigaMateriellaAnlaggningstillgangar",
    "PagaendeNyanlaggningarForskottMateriellaAnlaggningstillgangar",
  ),
  "finansiellaAnlaggningstillgangar": (
    "AndelarKoncernforetag",
    "FordringarKoncernforetagLangfristiga",
    "AndelarIntresseforetagGemensamtStyrdaForetag",
    "FordringarIntresseforetagGemensamtStyrdaForetagLangfristiga",
    "AgarintressenOvrigaForetag",
    "FordringarOvrigaForetagAgarintresseLangfristiga",
    "AndraLangfristigaVardepappersinnehav",
    "LanDelagareNarstaende",
    "AndraLangfristigaFordringar",
  ),
  "varulager": (
    "LagerRavarorFornodenheter",
    "LagerVarorUnderTillverkning",
    "LagerFardigaVarorHandelsvaror",
    "PagaendeArbetenAnnansRakningOmsattningstillgangar",
    "ForskottTillLeverantorer",
    "OvrigaLagertillgangar",
  ),
  "kortfristigaFordringar": (
    "Kundfordringar",
    "FordringarKoncernforetagKortfristiga",
    "FordringarIntresseforetagGemensamtStyrdaForetagKortfristiga",
    "FordringarOvrigaforetagAgarintresseKortfristiga",
    "OvrigaFordringarKortfristiga",
    "UpparbetadEjFaktureradIntakt",
    "ForutbetaldaKostnaderUpplupnaIntakter",
  ),
  "kortfristigaPlaceringar": ("AndelarKoncernforetagKortfristiga", "OvrigaKortfristigaPlaceringar"),
  "kassaBank": ("KassaBankExklRedovisningsmedel", "Redovisningsmedel"),
  "bundetEgetKapital": (
    "Aktiekapital",
    "EjRegistreratAktiekapital",
    "Medlemsinsatser",
    "Forlagsinsatser",
    "OverkursfondBunden",
    "Uppskrivningsfond",
    "Reservfond",
  ),
  "frittEgetKapital": ("Overkursfond", "BalanseratResultat", "AretsResultatEgetKapital"),
  "obeskattadeReserver": ("Periodiseringsfonder", "AckumuleradeOveravskrivningar", "OvrigaObeskattadeReserver"),
  "avsattningar": ("AvsattningarPensionerLiknandeForpliktelserEnligtLag", "OvrigaAvsattningarPensionerLiknandeForpliktelser", "OvrigaAvsattningar"),
  "langfristigaSkulder": (
    "Obligationslan",
    "CheckrakningskreditLangfristig",
    "OvrigaLangfristigaSkulderKreditinstitut",
    "SkulderKoncernforetagLangfristiga",
    "SkulderIntresseforetagGemensamtStyrdaForetagLangfristiga",
    "SkulderOvrigaForetagAgarintresseLangfristiga",
    "OvrigaLangfristigaSkulder",
  ),
  "kortfristigaSkulder": (
    "ForskottFranKunder",
    "CheckrakningskreditKortfristig",
    "OvrigaKortfristigaSkulderKreditinstitut",
    "PagaendeArbetenAnnansRakningKortfristigaSkulder",
    "FaktureradEjUpparbetadIntakt",
    "Leverantorsskulder",
    "Vaxelskulder",
    "SkulderKoncernforetagKortfristiga",
    "SkulderIntresseforetagGemensamtStyrdaForetagKortfristiga",
    "SkulderOvrigaForetagAgarintresseKortfristiga",
    "Skatteskulder",
    "OvrigaKortfristigaSkulder",
    "UpplupnaKostnaderForutbetaldaIntakter",
  ),
}


@dataclass(frozen=True)
class K2BrSection:
  """A BR section that holds posts, and so accounts, directly."""

  key: str
  label: str
  concepts: tuple[str, ...]


@dataclass(frozen=True)
class K2BrHeading:
  """A heading whose total is the sum of its sections (Anläggningstillgångar, Eget kapital)."""

  key: Literal["anlaggningstillgangar", "omsattningstillgangar", "egetKapital"]
  label: str
  sections: tuple[K2BrSection, ...]


@dataclass(frozen=True)
class K2BrLayout:
  assets: tuple[K2BrSection | K2BrHeading, ...]
  equity_liabilities: tuple[K2BrSection | K2BrHeading, ...]


def _section(key: str, label: str) -> K2BrSection:
  return K2BrSection(key, label, BR_SECTION_CONCEPTS[key])


# The BR headings (ÅRL bilaga 1, K2 risbs) over the sections above, in uppställningsform order. The labels are the headings
# the årsredovisning prints (build_br_rows in statement_rows.py); "Tecknat men ej inbetalt kapital" is a post of its own
# above Anläggningstillgångar.
K2_BR_LAYOUT = K2BrLayout(
  assets=(
    _section("tecknatEjInbetaltKapital", "Tecknat men ej inbetalt kapital"),
    K2BrHeading(
      "anlaggningstillgangar",
      "Anläggningstillgångar",
      (
        _section("immateriellaAnlaggningstillgangar", "Immateriella anläggningstillgångar"),
        _section("materiellaAnlaggningstillgangar", "Materiella anläggningstillgångar"),
        _section("finansiellaAnlaggningstillgangar", "Finansiella anläggningstillgångar"),
      ),
    ),
    K2BrHeading(
      "omsattningstillgangar",
      "Omsättningstillgångar",
      (
        _section("varulager", "Varulager m.m."),
        _section("kortfristigaFordringar", "Kortfristiga fordringar"),
        _section("kortfristigaPlaceringar", "Kortfristiga placeringar"),
        _section("kassaBank", "Kassa och bank"),
      ),
    ),
  ),
  equity_liabilities=(
    K2BrHeading(
      "egetKapital",
      "Eget kapital",
      (_section("bundetEgetKapital", "Bundet eget kapital"), _section("frittEgetKapital", "Fritt eget kapital")),
    ),
    _section("obeskattadeReserver", "Obeskattade reserver"),
    _section("avsattningar", "Avsättningar"),
    _section("langfristigaSkulder", "Långfristiga skulder"),
    _section("kortfristigaSkulder", "Kortfristiga skulder"),
  ),
)

_BR_SECTION_BY_CONCEPT = {concept: key for key, concepts in BR_SECTION_CONCEPTS.items() for concept in concepts}

_DEVELOPMENT_FUND = (
  "Fond för utvecklingsutgifter (2089) redovisas under Reservfond: granska klassificeringen (K2 tillåter inte aktivering av egenupparbetade utgifter)."
)
_MAINTENANCE_FUND = "Fond för yttre underhåll (2088) redovisas under Reservfond: granska klassificeringen."
_MOVE_TO_INSATSER = "flytta saldot till 2083 Medlemsinsatser eller 2084 Förlagsinsatser innan årsredovisningen upprättas."

# Accounts that map to a "nearest" post and deserve a manual-review nudge.
_RECLASSIFIED_ACCOUNTS = {
  "2083": "Medlemsinsatser (2083) redovisas under Reservfond: granska klassificeringen.",
  "2084": "Förlagsinsatser (2084) redovisas under Reservfond: granska klassificeringen.",
  "2088": _MAINTENANCE_FUND,
  "2089": _DEVELOPMENT_FUND,
}
_RECLASSIFIED_ACCOUNTS_EKONOMISK_FORENING = {
  "2080": f"Aktiekapital (2080) finns inte i en ekonomisk förening (EFL 1 kap.): {_MOVE_TO_INSATSER}",
  "2081": f"Aktiekapital (2081) finns inte i en ekonomisk förening (EFL 1 kap.): {_MOVE_TO_INSATSER}",
  "2082": "Ej registrerat aktiekapital (2082) finns inte i en ekonomisk förening: granska klassificeringen.",
  "2097": ("Överkursfond (2097) finns inte i en ekonomisk förening: granska klassificeringen (insatser hör till 2083/2087, förlagsinsatser till 2084)."),
  "2088": _MAINTENANCE_FUND,
  "2089": _DEVELOPMENT_FUND,
}

# K2 BR posts each shared sign-reclassification rule moves between (source, target). The rules themselves live in
# api.reports.sign_reclassification so INK2R presents the same balance sheet as the årsredovisning.
_SIGN_RECLASSIFICATION_POSTS: dict[SignReclassificationId, tuple[str, str]] = {
  "tax_account_credit_to_liability": ("OvrigaFordringarKortfristiga", "Skatteskulder"),
  "tax_liability_debit_to_receivable": ("Skatteskulder", "OvrigaFordringarKortfristiga"),
  "vat_liability_debit_to_receivable": ("OvrigaKortfristigaSkulder", "OvrigaFordringarKortfristiga"),
}

# Legal forms with their own K2 equity presentation. An aktiebolag shows share capital; an ekonomisk förening shows
# medlemsinsatser and förlagsinsatser as separate posts under bundet eget kapital (ÅRL 3 kap. 10 b §). Every other form
# renders with the aktiebolag layout and the reclassification warnings.
type K2LegalForm = Literal["aktiebolag", "ekonomisk_forening"]

# The aktiebolag table folds 2083/2084 into Reservfond (with a warning); an ekonomisk förening carries them as their own
# posts and warns about share capital instead, which it cannot have (EFL 1 kap.).
_AKTIEBOLAG_ONLY_EQUITY_CONCEPTS = {"Aktiekapital", "EjRegistreratAktiekapital", "OverkursfondBunden", "Overkursfond"}


def _forening_mappings() -> Iterable[PostMapping]:
  for mapping in K2_BR_MAPPINGS:
    # Share capital and överkursfond do not exist in a förening; a balance there is reported by the unmapped sweep and
    # the targeted warning above.
    if mapping.concept in _AKTIEBOLAG_ONLY_EQUITY_CONCEPTS:
      continue
    if mapping.concept == "Reservfond":
      # 2087 is "Insatsemission" for an ekonomisk förening in BAS: insatser credited through insatsemission are
      # medlemsinsatser (ÅRL 3 kap. 10 b §).
      yield PostMapping("Medlemsinsatser", "credit", (_r("2083", "2083"), _r("2087", "2087")))
      yield PostMapping("Forlagsinsatser", "credit", (_r("2084", "2084"),))
      yield replace(mapping, ranges=(_r("2086", "2086"), _r("2088", "2089")))
    else:
      yield mapping


K2_BR_MAPPINGS_EKONOMISK_FORENING: tuple[PostMapping, ...] = tuple(_forening_mappings())


def k2_br_mappings_for(legal_form: K2LegalForm) -> tuple[PostMapping, ...]:
  return K2_BR_MAPPINGS_EKONOMISK_FORENING if legal_form == "ekonomisk_forening" else K2_BR_MAPPINGS


def k2_legal_form_for(entity_type: EntityType) -> K2LegalForm:
  """The equity table a company's årsredovisning is mapped with: member capital (medlemsinsatser, förlagsinsatser) or share
  capital. A form that prepares no årsredovisning gets the share-capital table, whose asset and liability posts every
  table shares."""
  return "ekonomisk_forening" if supports_member_capital(entity_type) else "aktiebolag"


def k2_legal_form_of(entity_type: str) -> K2LegalForm:
  """k2_legal_form_for over the entity_type the annual report carries, which is 'unknown' for a company whose form is not
  set: that company is mapped with the share-capital table. Every mapping of one report (the statements, each
  flerårsöversikt year, the iXBRL input and its cross-check) reads its table here, so they cannot disagree."""
  return k2_legal_form_for(entity_type) if is_entity_type(entity_type) else "aktiebolag"


def k2_br_post_for_account(account_number: str, legal_form: K2LegalForm) -> str | None:
  """The balance sheet post (K2 concept) a BAS account is presented in, by BAS range only. None when no post covers it."""
  return next((m.concept for m in k2_br_mappings_for(legal_form) if is_in_ranges(account_number, m.ranges)), None)


def k2_br_section_for_account(account_number: str, legal_form: K2LegalForm) -> str | None:
  """The BR section an account's balance is reported under in the årsredovisning, read from the same ranges and subtotal
  lists that drive map_trial_balances_to_k2. None when no post covers the account: the mapper reports such a balance as
  missing.

  By BAS range only. The statutory sign reclassifications (a credit 1630 to Skatteskulder) are a presentation of the post's
  total, not of the account, and an account-oriented report keeps the account where it was booked."""
  post = k2_br_post_for_account(account_number, legal_form)
  return _BR_SECTION_BY_CONCEPT.get(post) if post else None


@dataclass(frozen=True)
class StatementTotals:
  """Computed RR subtotals and BR totals, same orientation rules as the posts."""

  rorelseintakter: ConceptAmount
  rorelsekostnader: ConceptAmount
  rorelseresultat: ConceptAmount
  finansiella_poster: ConceptAmount
  resultat_efter_finansiella_poster: ConceptAmount
  bokslutsdispositioner: ConceptAmount
  resultat_fore_skatt: ConceptAmount
  arets_resultat: ConceptAmount
  anlaggningstillgangar: ConceptAmount
  immateriella_anlaggningstillgangar: ConceptAmount
  materiella_anlaggningstillgangar: ConceptAmount
  finansiella_anlaggningstillgangar: ConceptAmount
  varulager: ConceptAmount
  kortfristiga_fordringar: ConceptAmount
  kortfristiga_placeringar: ConceptAmount
  kassa_bank: ConceptAmount
  omsattningstillgangar: ConceptAmount
  tillgangar: ConceptAmount
  bundet_eget_kapital: ConceptAmount
  fritt_eget_kapital: ConceptAmount
  eget_kapital: ConceptAmount
  obeskattade_reserver: ConceptAmount
  avsattningar: ConceptAmount
  langfristiga_skulder: ConceptAmount
  kortfristiga_skulder: ConceptAmount
  eget_kapital_skulder: ConceptAmount


# The name of a total, as StatementTotals spells it.
type TotalKey = str
TOTAL_KEYS = tuple(f.name for f in fields(StatementTotals))


def br_total_key(section_key: str) -> TotalKey:
  """The StatementTotals field that holds the total of a BR section or heading (kassaBank: kassa_bank)."""
  return re.sub(r"[A-Z]", lambda capital: f"_{capital[0].lower()}", section_key)


@dataclass(frozen=True)
class UnmappedAccount:
  account: str
  name: str
  balance: Decimal


@dataclass(frozen=True)
class UnclosedYearDerivation:
  # The year's result according to its own income statement, exact.
  result: Decimal
  # What the equity result account held before the year began, exact.
  carried_in: Decimal


@dataclass(frozen=True)
class K2MappingResult:
  # The equity layout the mapping was built for.
  legal_form: K2LegalForm
  rr: ConceptAmounts
  br: ConceptAmounts
  totals: StatementTotals
  warnings: list[str]
  # Accounts with balances that no mapping covered (should be none).
  unmapped_accounts: list[UnmappedAccount] = field(default_factory=list)
  # With `current_year_open`: the current year's Årets resultat was derived from the income statement (exact amounts),
  # because its result is not closed into equity yet.
  current_year_derived: UnclosedYearDerivation | None = None
  # 'k3': the mapping carries K3's own posts (k3_presentation.py). None for K2.
  presentation: Literal["k3"] | None = None


_ARETS_RESULTAT = "AretsResultatEgetKapital"
_BALANSERAT_RESULTAT = "BalanseratResultat"
_NOTHING = ConceptAmount(_ZERO)


def _kr(value: Number | None) -> str:
  """A whole-krona figure as the TS interpolates the number."""
  return f"{int(to_double(value or 0))}"


def _net_balance(row: TrialBalanceRow, orientation: Balance) -> Decimal:
  balance = round_ore(net(row, "closing"))
  return balance if orientation == "debit" else -balance


def _exact_sum(rows: Iterable[TrialBalanceRow], ranges: Sequence[AccountRange], balance: Balance) -> Decimal:
  return sum_ore(_net_balance(row, balance) for row in rows if is_in_ranges(row["account_number"], ranges))


def _is_result_account(account: str) -> bool:
  """BAS class 3-8: the result accounts, 8990-8999 included."""
  return "3" <= account < "9"


def _derive_unclosed_year_result(
  full_rows: Sequence[TrialBalanceRow], rr_exact: ConceptAmounts, br_exact: ConceptAmounts, year: YearField, result_mapping: PostMapping
) -> UnclosedYearDerivation | None:
  """The equity of a year that was never closed in these books.

  Closing a year moves its result off the result accounts (class 3-8) onto the equity result account (2099); the mapper then
  reads Årets resultat there. A year that was closed in another system and imported without that entry has the result still
  on the result accounts: read as booked, the year's balance sheet is out by exactly the result. For the current year that
  is the user's to fix (book the closing) and the mapper warns. A comparison year is behind them, and its closing balance
  is what the next year has to open on (balanskontinuitet, ÅRL 2 kap. 4 § p. 7), result included. So its equity is derived
  here instead of demanded.

  Returns the derivation only when the books explain it to the öre:
    1. the result still on the result accounts of the full trial balance IS the income statement's result (nothing was
       closed, anywhere), and
    2. that amount is exactly what the balance sheet is out by, and
    3. the equity result account is empty, or holds a balance that was carried in and not touched during the year. Such a
       balance is an earlier year's result (2099 only ever holds the current year's result and moves to 2098 at year
       start), so it is presented with 2098 under Balanserat resultat.
  Anything else (a result closed against another account, a balance on 2099 that moved during the year, a difference that is
  not the result) returns None: the figures stay as booked and the checks after smoothing warn. None too when the year is
  already consistent."""
  exact = _compute_totals(rr_exact, br_exact)
  result, assets, eq_liab = exact.arets_resultat.of(year), exact.tillgangar.of(year), exact.eget_kapital_skulder.of(year)
  booked = br_exact.get(_ARETS_RESULTAT, _NOTHING).of(year)
  if result is None or assets is None or eq_liab is None or booked is None:
    return None

  gap = round_ore(assets - eq_liab)
  if is_zero_ore(gap) and equal_ore(result, booked):
    return None

  unclosed = sum_ore(_net_balance(row, "credit") for row in full_rows if _is_result_account(row["account_number"]))
  if not equal_ore(unclosed, result) or not equal_ore(gap, unclosed):
    return None
  if is_zero_ore(booked):
    return UnclosedYearDerivation(result, _ZERO)

  # A balance without its period activity is never read as untouched.
  untouched = all(
    row.get("period_debit") is not None and row.get("period_credit") is not None and is_zero_ore(row["period_debit"]) and is_zero_ore(row["period_credit"])
    for row in full_rows
    if is_in_ranges(row["account_number"], result_mapping.ranges)
  )
  return UnclosedYearDerivation(result, booked) if untouched else None


def _unclosed_year_notice(derivation: UnclosedYearDerivation, account: str) -> str:
  """Tells the reader which comparison figures were derived, and to check them."""
  parts: list[str] = []
  if not is_zero_ore(derivation.result):
    parts.append(
      f"Jämförelseåret avslutades aldrig i bokföringen: årets resultat ({_kr(round_whole(derivation.result))} kr) står kvar på resultatkontona. Årets "
      + "resultat i jämförelseårets balansräkning är därför hämtat från resultaträkningen."
    )
  if not is_zero_ore(derivation.carried_in):
    parts.append(
      f"Saldot på konto {account} ({_kr(round_whole(derivation.carried_in))} kr) fanns redan vid jämförelseårets ingång och visas som Balanserat resultat."
    )
  parts.append("Stäm av jämförelsetalen mot föregående års fastställda årsredovisning.")
  return " ".join(parts)


def _exact_amount(mapping: PostMapping, current: Sequence[TrialBalanceRow], previous: Sequence[TrialBalanceRow] | None) -> ConceptAmount:
  return ConceptAmount(
    _exact_sum(current, mapping.ranges, mapping.balance),
    None if previous is None else _exact_sum(previous, mapping.ranges, mapping.balance),
  )


def _deviating_rows_total(rows: Iterable[TrialBalanceRow], rule: SignReclassificationRule) -> Decimal:
  balances = (_net_balance(row, rule.balance) for row in rows if is_in_ranges(row["account_number"], rule.ranges))
  return sum_ore(balance for balance in balances if balance < 0)


def _apply_sign_reclassifications(
  br: ConceptAmounts, current: Sequence[TrialBalanceRow], previous: Sequence[TrialBalanceRow] | None, warnings: list[str]
) -> None:
  for rule in SIGN_RECLASSIFICATION_RULES:
    source, target = _SIGN_RECLASSIFICATION_POSTS[rule.id]
    reclassified = False
    for year, rows in zip(_YEARS, (current, previous), strict=True):
      if rows is None:
        continue
      deviating = _deviating_rows_total(rows, rule) if rule.mode == "deviating_rows" else _exact_sum(rows, rule.ranges, rule.balance)
      if deviating >= 0:
        continue
      _adjust_concept(br, source, year, -deviating)
      _adjust_concept(br, target, year, -deviating)
      reclassified = True
    if reclassified:
      warnings.append(rule.warning)


def _add(a: ConceptAmount, b: ConceptAmount, sign: int = 1) -> ConceptAmount:
  previous = None if a.previous is None and b.previous is None else round_ore((a.previous or _ZERO) + sign * (b.previous or _ZERO))
  return ConceptAmount(round_ore(a.current + sign * b.current), previous)


def _sum_concepts(amounts: Mapping[str, ConceptAmount], *concepts: str, minus: tuple[str, ...] = ()) -> ConceptAmount:
  total = _NOTHING
  for concept in concepts:
    total = _add(total, amounts.get(concept, _NOTHING), -1 if concept in minus else 1)
  return total


def map_trial_balances_to_k2(
  current: TrialBalancePair,
  previous: TrialBalancePair | None,
  *,
  legal_form: K2LegalForm = "aktiebolag",
  current_is_prior_year: bool = False,
  current_year_open: bool = False,
) -> K2MappingResult:
  """Map current and previous trial balance pairs onto the K2 risbs posts.

  RR concepts come from the pre-closing trial balance (the closing entry zeroes class 3-8); BR concepts come from the full
  one (the closing entry books 2099). See TrialBalancePair.

  The current year must be closed in the books: an unbooked result is reported, never filled in. Only a year the caller marks
  as still open (`current_year_open`: no closing entry yet) has it derived for a preview, and the result names it
  (current_year_derived) without a notice: the caller decides what it may be used for. The comparison year is not the user's
  to close now, so when it never was, its Årets resultat is derived from its own income statement and a notice says so.
  `current_is_prior_year`: the pair mapped as `current` is an earlier year shown as history (the flerårsöversikt maps each
  prior year on its own); it gets the comparison year's treatment.

  `previous` None is the first fiscal year (jämförelsesiffror omitted, which kontrollera 3006/3007 accepts only for year
  one)."""
  br_mappings = k2_br_mappings_for(legal_form)
  reclassified_accounts = _RECLASSIFIED_ACCOUNTS_EKONOMISK_FORENING if legal_form == "ekonomisk_forening" else _RECLASSIFIED_ACCOUNTS
  warnings: list[str] = []
  previous_full = previous.full if previous else None

  rr_exact = {m.concept: _exact_amount(m, current.pre_closing, previous.pre_closing if previous else None) for m in K2_RR_MAPPINGS}
  rr = {concept: _whole(exact) for concept, exact in rr_exact.items()}
  br_exact = {m.concept: _exact_amount(m, current.full, previous_full) for m in br_mappings}
  _apply_sign_reclassifications(br_exact, current.full, previous_full, warnings)

  # A finished year (the comparison year, or a prior year mapped on its own for the flerårsöversikt) has its equity derived
  # when it was never closed in these books. Done on the exact amounts, before the posts are rounded, so the rounding and
  # residual smoothing below treat a derived Årets resultat exactly like a booked one.
  result_mapping = next(m for m in br_mappings if m.concept == _ARETS_RESULTAT)
  result_account = result_mapping.ranges[0].start
  unclosed_year_notices: list[str] = []
  current_year_derived: UnclosedYearDerivation | None = None
  finished_years: list[tuple[YearField, Sequence[TrialBalanceRow]]] = []
  if current_is_prior_year or current_year_open:
    finished_years.append(("current", current.full))
  if previous:
    finished_years.append(("previous", previous.full))
  for year, full_rows in finished_years:
    derivation = _derive_unclosed_year_result(full_rows, rr_exact, br_exact, year, result_mapping)
    if derivation is None:
      continue
    br_exact[_ARETS_RESULTAT] = br_exact[_ARETS_RESULTAT].with_year(year, derivation.result)
    _adjust_concept(br_exact, _BALANSERAT_RESULTAT, year, derivation.carried_in)
    if year == "current" and current_year_open and not current_is_prior_year:
      current_year_derived = derivation
    else:
      unclosed_year_notices.append(_unclosed_year_notice(derivation, result_account))

  br = {concept: _whole(br_exact[concept]) for concept in (m.concept for m in br_mappings)}

  unmapped_accounts = _sweep(current, previous, (*K2_RR_MAPPINGS, *br_mappings), reclassified_accounts, warnings)
  warnings += [
    f"Konto {u.account} ({u.name}) med saldo {_kr(u.balance)} kr täcks inte av K2-mappningen: beloppet saknas i årsredovisningen." for u in unmapped_accounts
  ]

  totals = _compute_totals(rr, br)

  # Öre-rounding residual smoothing. Every tagged post is independently rounded to whole SEK, so the sum of rounded posts can
  # drift by 1 kr from the rounded exact total even though the underlying trial balance ties to the öre. Bolagsverket
  # compares the tagged totals exactly (kontrollera 3005), so the residual is distributed back into a line item instead of
  # tolerated. Deterministic rule, per year:
  #   - BR: each side is reconciled to its rounded exact total. The residual is assigned only to a post with an exact öre
  #     amount on that side. Exact whole-krona posts, such as a booked reserve, are never changed.
  #   - RR: the residual (the RR result less konto 2099) is absorbed by the RR posts nearest to it: cost posts are increased
  #     by the residual, income posts decreased (ties broken toward the EARLIER post).
  # Multi-krona residuals are distributed over multiple fractional posts. A residual without enough fractional posts is left
  # for the exact balance checks below instead of changing a booked whole-krona amount.
  smoothed_any = False
  for year in _YEARS:
    if year == "previous" and previous is None:
      continue
    rr_smoothed = _smooth_rr_residual(rr, rr_exact, br, br_exact, totals, year)
    br_smoothed = _smooth_br_residual(br, br_exact, totals, year, br_mappings)
    smoothed_any = smoothed_any or rr_smoothed or br_smoothed
  if smoothed_any:
    totals = _compute_totals(rr, br)

  # Internal consistency: the RR result must equal BR 2099 (årets resultat) EXACTLY. Rounding residuals were smoothed above,
  # so any remaining difference is a data problem.
  br_result = br[_ARETS_RESULTAT]
  if totals.arets_resultat.current != br_result.current:
    warnings.append(
      f"Årets resultat enligt resultaträkningen ({_kr(totals.arets_resultat.current)} kr) stämmer inte med konto 2099 ({_kr(br_result.current)} kr). "
      + "Kontrollera att bokslutet är genomfört (resultatdisposition bokad)."
    )
  if totals.tillgangar.current != totals.eget_kapital_skulder.current:
    warnings.append(
      f"Balansräkningen balanserar inte: Summa tillgångar {_kr(totals.tillgangar.current)} kr ≠ Summa eget kapital och skulder "
      + f"{_kr(totals.eget_kapital_skulder.current)} kr (kontrollera-kod 3005)."
    )

  # The comparison year gets the same two checks. A year that was simply never closed has been derived above and passes them;
  # what is left is a difference the books do not explain, and a comparison figure is never adjusted on a guess: the figures
  # stay as booked and the reader is told.
  warnings += unclosed_year_notices
  if previous:
    as_booked = "Jämförelsetalen visas som de är bokförda: stäm av dem mot föregående års fastställda årsredovisning."
    if totals.arets_resultat.previous != br_result.previous:
      warnings.append(
        f"Jämförelseårets resultat enligt resultaträkningen ({_kr(totals.arets_resultat.previous)} kr) stämmer inte "
        + f"med konto {result_account} ({_kr(br_result.previous)} kr), och skillnaden kan inte förklaras av ett år som aldrig avslutades. {as_booked}"
      )
    if totals.tillgangar.previous != totals.eget_kapital_skulder.previous:
      warnings.append(
        f"Jämförelseårets balansräkning balanserar inte: Summa tillgångar {_kr(totals.tillgangar.previous)} kr ≠ Summa eget kapital och skulder "
        + f"{_kr(totals.eget_kapital_skulder.previous)} kr. {as_booked}"
      )

  return K2MappingResult(legal_form, rr, br, totals, warnings, unmapped_accounts, current_year_derived)


def _whole(exact: ConceptAmount) -> ConceptAmount:
  return ConceptAmount(round_whole(exact.current), None if exact.previous is None else round_whole(exact.previous))


def _sweep(
  current: TrialBalancePair,
  previous: TrialBalancePair | None,
  mappings: Sequence[PostMapping],
  reclassified_accounts: Mapping[str, str],
  warnings: list[str],
) -> list[UnmappedAccount]:
  """Reclassification and unmapped sweep over balance-carrying accounts. Both trial balance variants are swept: the full one
  exposes unmapped BR accounts, the pre-closing one unmapped RR accounts (zeroed in the full one)."""
  unmapped: dict[str, UnmappedAccount] = {}
  seen: set[str] = set()
  variants = [current.full, current.pre_closing, *((previous.full, previous.pre_closing) if previous else ())]
  for row in (row for rows in variants for row in rows):
    account, name = row["account_number"], row["account_name"]
    balance = js_math_round(to_double(amount(row, "closing_debit")) - to_double(amount(row, "closing_credit")))
    if balance == 0:
      continue
    # A year imported already closed by another system carries the result on 8999, which is exactly what the RR sum derives
    # (feedback seq 345150): say so, and ask for nothing. Årets resultat (8990-8999) is deliberately mapped to no K2
    # concept: the RR ranges stop at 8989 and _compute_totals derives it from the RR sum.
    if is_arets_resultat_account(account):
      if account not in seen:
        seen.add(account)
        warnings.append(f"Konto {account} ({name}) ingår inte i K2-mappningen: årets resultat beräknas från resultaträkningens summa. Ingen åtgärd behövs.")
      continue
    if account in reclassified_accounts and account not in seen:
      seen.add(account)
      warnings.append(reclassified_accounts[account])
    if account not in unmapped and not any(is_in_ranges(account, m.ranges) for m in mappings):
      unmapped[account] = UnmappedAccount(account, name, Decimal(int(balance)))
  return list(unmapped.values())


def _adjust_concept(amounts: ConceptAmounts, concept: str, year: YearField, delta: Decimal | int) -> None:
  existing = amounts.get(concept, _NOTHING)
  amounts[concept] = existing.with_year(year, round_ore((existing.of(year) or _ZERO) + delta))


def _fractional(rounded: Decimal | None, exact: Decimal | None) -> bool:
  """Whether the post was rounded: only such a post may take a residual."""
  return rounded is not None and exact is not None and abs(exact - rounded) >= Decimal("0.000001")


def _smooth_rr_residual(
  rr: ConceptAmounts, rr_exact: ConceptAmounts, br: ConceptAmounts, br_exact: ConceptAmounts, totals: StatementTotals, year: YearField
) -> bool:
  """Absorb a 1 kr rounding residual between the RR result and BR 2099."""
  target, result = br[_ARETS_RESULTAT].of(year), totals.arets_resultat.of(year)
  if target is None or result is None:
    return False
  diff = result - target
  if diff == 0:
    return False
  exact_result, exact_target = _compute_totals(rr_exact, br_exact).arets_resultat.of(year), br_exact[_ARETS_RESULTAT].of(year)
  if exact_result is None or exact_target is None or not equal_ore(exact_result, exact_target):
    return False

  direction = 1 if diff > 0 else -1
  candidates: list[tuple[float, str, int]] = []
  for mapping in K2_RR_MAPPINGS:
    rounded, exact = rr[mapping.concept].of(year), rr_exact[mapping.concept].of(year)
    if rounded is None or exact is None or not _fractional(rounded, exact):
      continue
    delta = direction if mapping.balance == "debit" else -direction
    candidates.append((abs(to_double(rounded) + delta - to_double(exact)), mapping.concept, delta))
  candidates.sort(key=lambda candidate: candidate[0])
  count = int(abs(diff))
  if len(candidates) < count:
    return False
  for _, concept, delta in candidates[:count]:
    _adjust_concept(rr, concept, year, delta)
  return True


# Equity and liabilities are everything from Aktiekapital onwards.
_ASSET_MAPPINGS = K2_BR_MAPPINGS[: next(i for i, m in enumerate(K2_BR_MAPPINGS) if m.concept == "Aktiekapital")]


def _smooth_br_residual(br: ConceptAmounts, br_exact: ConceptAmounts, totals: StatementTotals, year: YearField, br_mappings: Sequence[PostMapping]) -> bool:
  """Reconcile each BR side to its own rounded exact total without changing exact posts. Residuals must not be netted across
  sides: doing so could make the balance check pass while leaving one reported side different from its exact accounting
  total.

  The equity candidates come from the table the mapping was built with: an ekonomisk förening carries Medlemsinsatser and
  Forlagsinsatser instead of the aktiebolag concepts. The asset mappings are shared by every legal form, so everything else
  in the table is the equity/liability side."""
  exact_totals = _compute_totals({}, br_exact)
  assets, eq_liab = totals.tillgangar.of(year), totals.eget_kapital_skulder.of(year)
  exact_assets, exact_eq_liab = exact_totals.tillgangar.of(year), exact_totals.eget_kapital_skulder.of(year)
  if assets is None or eq_liab is None or exact_assets is None or exact_eq_liab is None or not equal_ore(exact_assets, exact_eq_liab):
    return False

  eq_liab_mappings = [m for m in br_mappings if m not in _ASSET_MAPPINGS]
  sides = ((_ASSET_MAPPINGS, round_whole(exact_assets) - assets), (eq_liab_mappings, round_whole(exact_eq_liab) - eq_liab))
  plan: list[tuple[str, int]] = []
  for mappings, residual in sides:
    if residual == 0:
      continue
    direction = 1 if residual > 0 else -1
    candidates: list[tuple[float, str]] = []
    for mapping in mappings:
      rounded, exact = br[mapping.concept].of(year), br_exact[mapping.concept].of(year)
      if mapping.concept == _ARETS_RESULTAT or rounded is None or exact is None or not _fractional(rounded, exact):
        continue
      candidates.append((abs(to_double(rounded) + direction - to_double(exact)), mapping.concept))
    candidates.sort(key=lambda candidate: candidate[0])
    count = int(abs(residual))
    if len(candidates) < count:
      return False
    plan += [(concept, direction) for _, concept in candidates[:count]]
  for concept, delta in plan:
    _adjust_concept(br, concept, year, delta)
  return bool(plan)


def _compute_totals(rr: Mapping[str, ConceptAmount], br: Mapping[str, ConceptAmount]) -> StatementTotals:
  # RR subtotals (credit-positive orientation).
  rorelseintakter = _sum_concepts(
    rr,
    "Nettoomsattning",
    "ForandringLagerProdukterIArbeteFardigaVarorPagaendeArbetenAnnansRakning",
    "AktiveratArbeteEgenRakning",
    "OvrigaRorelseintakter",
  )
  rorelsekostnader = _sum_concepts(
    rr,
    "RavarorFornodenheterKostnader",
    "HandelsvarorKostnader",
    "OvrigaExternaKostnader",
    "Personalkostnader",
    "AvskrivningarNedskrivningarMateriellaImmateriellaAnlaggningstillgangar",
    "NedskrivningarOmsattningstillgangarUtoverNormalaNedskrivningar",
    "OvrigaRorelsekostnader",
  )
  rorelseresultat = _add(rorelseintakter, rorelsekostnader, -1)
  finansiella_poster = _sum_concepts(
    rr,
    "ResultatAndelarKoncernforetag",
    "ResultatAndelarIntresseforetagGemensamtStyrda",
    "ResultatOvrigaforetagAgarintresse",
    "ResultatOvrigaFinansiellaAnlaggningstillgangar",
    "OvrigaRanteintakterLiknandeResultatposter",
    "NedskrivningarFinansiellaAnlaggningstillgangarKortfristigaPlaceringar",
    "RantekostnaderLiknandeResultatposter",
    minus=("NedskrivningarFinansiellaAnlaggningstillgangarKortfristigaPlaceringar", "RantekostnaderLiknandeResultatposter"),
  )
  resultat_efter_finansiella_poster = _add(rorelseresultat, finansiella_poster)
  bokslutsdispositioner = _sum_concepts(
    rr,
    "ErhallnaKoncernbidrag",
    "LamnadeKoncernbidrag",
    "ForandringPeriodiseringsfond",
    "ForandringOveravskrivningar",
    "OvrigaBokslutsdispositioner",
    minus=("LamnadeKoncernbidrag",),
  )
  resultat_fore_skatt = _add(resultat_efter_finansiella_poster, bokslutsdispositioner)
  skatter = _sum_concepts(rr, "SkattAretsResultat", "OvrigaSkatter")

  # BR totals, over the post lists of BR_SECTION_CONCEPTS.
  s = {key: _sum_concepts(br, *concepts) for key, concepts in BR_SECTION_CONCEPTS.items()}
  anlaggningstillgangar = _add(_add(s["immateriellaAnlaggningstillgangar"], s["materiellaAnlaggningstillgangar"]), s["finansiellaAnlaggningstillgangar"])
  omsattningstillgangar = _add(_add(s["varulager"], s["kortfristigaFordringar"]), _add(s["kortfristigaPlaceringar"], s["kassaBank"]))
  eget_kapital = _add(s["bundetEgetKapital"], s["frittEgetKapital"])
  return StatementTotals(
    rorelseintakter=rorelseintakter,
    rorelsekostnader=rorelsekostnader,
    rorelseresultat=rorelseresultat,
    finansiella_poster=finansiella_poster,
    resultat_efter_finansiella_poster=resultat_efter_finansiella_poster,
    bokslutsdispositioner=bokslutsdispositioner,
    resultat_fore_skatt=resultat_fore_skatt,
    arets_resultat=_add(resultat_fore_skatt, skatter, -1),
    anlaggningstillgangar=anlaggningstillgangar,
    omsattningstillgangar=omsattningstillgangar,
    tillgangar=_add(_add(s["tecknatEjInbetaltKapital"], anlaggningstillgangar), omsattningstillgangar),
    eget_kapital=eget_kapital,
    eget_kapital_skulder=_add(_add(_add(eget_kapital, s["obeskattadeReserver"]), _add(s["avsattningar"], s["langfristigaSkulder"])), s["kortfristigaSkulder"]),
    **{br_total_key(key): amount for key, amount in s.items() if key != "tecknatEjInbetaltKapital"},
  )
