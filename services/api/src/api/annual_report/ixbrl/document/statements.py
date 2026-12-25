"""The resultaträkning and balansräkning as data (src/lib/bokslut/ixbrl/document/statements.ts): one row list per
framework (K2 AB risbs 2024-09-12, K3 AB risbs 2021-10-31), read by both documents, the iXBRL and the PDF
(statement_rows.py). The K3 lists follow the K3 forms' presentation linkbases (fisbn, fbs) in order; the K2 lists reproduce
the layout the K2 document has always had.

Amounts come from the mapper: posts from `rr`/`br` (concept-keyed), sums from `totals`. A group is printed only when its
total is non-zero in either year; a post only when it is non-zero, unless `always_show` (printed_rows, the one reading of
that rule).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.annual_report.ixbrl.document.ix import FactWriter
from api.annual_report.ixbrl.document.layout import Ctx, YearContexts, fmt_range, money_row, num_head, section_row
from api.annual_report.ixbrl.document.xml import el, escape_text
from api.annual_report.ixbrl.k2_mapper import ConceptAmount, StatementTotals, TotalKey
from api.annual_report.ixbrl.types import IxbrlArsredovisningInput, IxbrlStatementRecords


@dataclass(frozen=True)
class HeadingNode:
  label: str
  level: Literal["section", "subsection"]


@dataclass(frozen=True)
class PostNode:
  label: str
  concept: str
  indent: bool = True
  display_minus: bool = False
  always_show: bool = False


@dataclass(frozen=True)
class SumNode:
  label: str
  concept: str
  total: TotalKey
  row_class: Literal["subtotal", "total"]
  display_minus: bool = False


@dataclass(frozen=True)
class GroupNode:
  show_if: TotalKey
  children: "tuple[StatementNode, ...]"


type StatementNode = HeadingNode | PostNode | SumNode | GroupNode

_post = PostNode


def _cost(label: str, concept: str) -> StatementNode:
  return PostNode(label, concept, display_minus=True)


def _subtotal(label: str, concept: str, total: TotalKey, *, display_minus: bool = False) -> StatementNode:
  return SumNode(label, concept, total, "subtotal", display_minus)


def _grand_total(label: str, concept: str, total: TotalKey) -> StatementNode:
  return SumNode(label, concept, total, "total")


def _section(label: str) -> StatementNode:
  return HeadingNode(label, "section")


def _subsection(label: str) -> StatementNode:
  return HeadingNode(label, "subsection")


def _group(show_if: TotalKey, *children: StatementNode) -> StatementNode:
  return GroupNode(show_if, children)


def _resultatrakning(other_appropriations: str) -> tuple[StatementNode, ...]:
  """Kostnadsslagsindelad."""
  return (
    _section("Rörelseintäkter, lagerförändringar m.m."),
    _post("Nettoomsättning", "Nettoomsattning", always_show=True),
    _post(
      "Förändring av lager av produkter i arbete, färdiga varor och pågående arbete för annans räkning",
      "ForandringLagerProdukterIArbeteFardigaVarorPagaendeArbetenAnnansRakning",
    ),
    _post("Aktiverat arbete för egen räkning", "AktiveratArbeteEgenRakning"),
    _post("Övriga rörelseintäkter", "OvrigaRorelseintakter"),
    _subtotal("Summa rörelseintäkter, lagerförändringar m.m.", "RorelseintakterLagerforandringarMm", "rorelseintakter"),
    _section("Rörelsekostnader"),
    _cost("Råvaror och förnödenheter", "RavarorFornodenheterKostnader"),
    _cost("Handelsvaror", "HandelsvarorKostnader"),
    _cost("Övriga externa kostnader", "OvrigaExternaKostnader"),
    _cost("Personalkostnader", "Personalkostnader"),
    _cost(
      "Av- och nedskrivningar av materiella och immateriella anläggningstillgångar",
      "AvskrivningarNedskrivningarMateriellaImmateriellaAnlaggningstillgangar",
    ),
    _cost(
      "Nedskrivningar av omsättningstillgångar utöver normala nedskrivningar",
      "NedskrivningarOmsattningstillgangarUtoverNormalaNedskrivningar",
    ),
    _cost("Övriga rörelsekostnader", "OvrigaRorelsekostnader"),
    _subtotal("Summa rörelsekostnader", "Rorelsekostnader", "rorelsekostnader", display_minus=True),
    _subtotal("Rörelseresultat", "Rorelseresultat", "rorelseresultat"),
    _section("Finansiella poster"),
    _post("Resultat från andelar i koncernföretag", "ResultatAndelarKoncernforetag"),
    _post(
      "Resultat från andelar i intresseföretag och gemensamt styrda företag",
      "ResultatAndelarIntresseforetagGemensamtStyrda",
    ),
    _post("Resultat från övriga företag som det finns ett ägarintresse i", "ResultatOvrigaforetagAgarintresse"),
    _post("Resultat från övriga finansiella anläggningstillgångar", "ResultatOvrigaFinansiellaAnlaggningstillgangar"),
    _post("Övriga ränteintäkter och liknande resultatposter", "OvrigaRanteintakterLiknandeResultatposter"),
    _cost(
      "Nedskrivningar av finansiella anläggningstillgångar och kortfristiga placeringar",
      "NedskrivningarFinansiellaAnlaggningstillgangarKortfristigaPlaceringar",
    ),
    _cost("Räntekostnader och liknande resultatposter", "RantekostnaderLiknandeResultatposter"),
    _subtotal("Summa finansiella poster", "FinansiellaPoster", "finansiella_poster"),
    _subtotal("Resultat efter finansiella poster", "ResultatEfterFinansiellaPoster", "resultat_efter_finansiella_poster"),
    _group(
      "bokslutsdispositioner",
      _section("Bokslutsdispositioner"),
      _post("Erhållna koncernbidrag", "ErhallnaKoncernbidrag"),
      _cost("Lämnade koncernbidrag", "LamnadeKoncernbidrag"),
      _post("Förändring av periodiseringsfonder", "ForandringPeriodiseringsfond"),
      _post("Förändring av överavskrivningar", "ForandringOveravskrivningar"),
      _post("Övriga bokslutsdispositioner", other_appropriations),
      _subtotal("Summa bokslutsdispositioner", "Bokslutsdispositioner", "bokslutsdispositioner"),
    ),
    _subtotal("Resultat före skatt", "ResultatForeSkatt", "resultat_fore_skatt"),
    _section("Skatter"),
    _cost("Skatt på årets resultat", "SkattAretsResultat"),
    _cost("Övriga skatter", "OvrigaSkatter"),
    _grand_total("Årets resultat", "AretsResultat", "arets_resultat"),
  )


# K2 AB risbs 2024-09-12.
K2_RESULTATRAKNING = _resultatrakning("OvrigaBokslutsdispositioner")

# K3 AB risbs 2021-10-31 (fisbn): K3 names the other appropriations AndraBokslutsdispositioner.
K3_RESULTATRAKNING = _resultatrakning("AndraBokslutsdispositioner")

# K2 AB risbs 2024-09-12.
K2_BALANSRAKNING_TILLGANGAR: tuple[StatementNode, ...] = (
  _post("Tecknat men ej inbetalt kapital", "TecknatEjInbetaltKapital", indent=False),
  _section("Anläggningstillgångar"),
  _group(
    "immateriella_anlaggningstillgangar",
    _subsection("Immateriella anläggningstillgångar"),
    _post("Koncessioner, patent, licenser, varumärken samt liknande rättigheter", "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter"),
    _post("Hyresrätter och liknande rättigheter", "HyresratterLiknandeRattigheter"),
    _post("Goodwill", "Goodwill"),
    _post("Förskott avseende immateriella anläggningstillgångar", "ForskottImmateriellaAnlaggningstillgangar"),
    _subtotal("Summa immateriella anläggningstillgångar", "ImmateriellaAnlaggningstillgangar", "immateriella_anlaggningstillgangar"),
  ),
  _group(
    "materiella_anlaggningstillgangar",
    _subsection("Materiella anläggningstillgångar"),
    _post("Byggnader och mark", "ByggnaderMark"),
    _post("Maskiner och andra tekniska anläggningar", "MaskinerAndraTekniskaAnlaggningar"),
    _post("Inventarier, verktyg och installationer", "InventarierVerktygInstallationer"),
    _post("Förbättringsutgifter på annans fastighet", "ForbattringsutgifterAnnansFastighet"),
    _post("Övriga materiella anläggningstillgångar", "OvrigaMateriellaAnlaggningstillgangar"),
    _post("Pågående nyanläggningar och förskott avseende materiella anläggningstillgångar", "PagaendeNyanlaggningarForskottMateriellaAnlaggningstillgangar"),
    _subtotal("Summa materiella anläggningstillgångar", "MateriellaAnlaggningstillgangar", "materiella_anlaggningstillgangar"),
  ),
  _group(
    "finansiella_anlaggningstillgangar",
    _subsection("Finansiella anläggningstillgångar"),
    _post("Andelar i koncernföretag", "AndelarKoncernforetag"),
    _post("Fordringar hos koncernföretag", "FordringarKoncernforetagLangfristiga"),
    _post("Andelar i intresseföretag och gemensamt styrda företag", "AndelarIntresseforetagGemensamtStyrdaForetag"),
    _post("Fordringar hos intresseföretag och gemensamt styrda företag", "FordringarIntresseforetagGemensamtStyrdaForetagLangfristiga"),
    _post("Ägarintressen i övriga företag", "AgarintressenOvrigaForetag"),
    _post("Fordringar hos övriga företag som det finns ett ägarintresse i", "FordringarOvrigaForetagAgarintresseLangfristiga"),
    _post("Andra långfristiga värdepappersinnehav", "AndraLangfristigaVardepappersinnehav"),
    _post("Lån till delägare eller närstående", "LanDelagareNarstaende"),
    _post("Andra långfristiga fordringar", "AndraLangfristigaFordringar"),
    _subtotal("Summa finansiella anläggningstillgångar", "FinansiellaAnlaggningstillgangar", "finansiella_anlaggningstillgangar"),
  ),
  _subtotal("Summa anläggningstillgångar", "Anlaggningstillgangar", "anlaggningstillgangar"),
  _section("Omsättningstillgångar"),
  _group(
    "varulager",
    _subsection("Varulager m.m."),
    _post("Råvaror och förnödenheter", "LagerRavarorFornodenheter"),
    _post("Varor under tillverkning", "LagerVarorUnderTillverkning"),
    _post("Färdiga varor och handelsvaror", "LagerFardigaVarorHandelsvaror"),
    _post("Pågående arbete för annans räkning", "PagaendeArbetenAnnansRakningOmsattningstillgangar"),
    _post("Förskott till leverantörer", "ForskottTillLeverantorer"),
    _post("Övriga lagertillgångar", "OvrigaLagertillgangar"),
    _subtotal("Summa varulager m.m.", "VarulagerMm", "varulager"),
  ),
  _subsection("Kortfristiga fordringar"),
  _post("Kundfordringar", "Kundfordringar"),
  _post("Fordringar hos koncernföretag", "FordringarKoncernforetagKortfristiga"),
  _post("Fordringar hos intresseföretag och gemensamt styrda företag", "FordringarIntresseforetagGemensamtStyrdaForetagKortfristiga"),
  _post("Fordringar hos övriga företag som det finns ett ägarintresse i", "FordringarOvrigaforetagAgarintresseKortfristiga"),
  _post("Övriga fordringar", "OvrigaFordringarKortfristiga", always_show=True),
  _post("Upparbetad men ej fakturerad intäkt", "UpparbetadEjFaktureradIntakt"),
  _post("Förutbetalda kostnader och upplupna intäkter", "ForutbetaldaKostnaderUpplupnaIntakter"),
  _subtotal("Summa kortfristiga fordringar", "KortfristigaFordringar", "kortfristiga_fordringar"),
  _group(
    "kortfristiga_placeringar",
    _subsection("Kortfristiga placeringar"),
    _post("Andelar i koncernföretag", "AndelarKoncernforetagKortfristiga"),
    _post("Övriga kortfristiga placeringar", "OvrigaKortfristigaPlaceringar"),
    _subtotal("Summa kortfristiga placeringar", "KortfristigaPlaceringar", "kortfristiga_placeringar"),
  ),
  _subsection("Kassa och bank"),
  _post("Kassa och bank", "KassaBankExklRedovisningsmedel", always_show=True),
  _post("Redovisningsmedel", "Redovisningsmedel"),
  _subtotal("Summa kassa och bank", "KassaBank", "kassa_bank"),
  _subtotal("Summa omsättningstillgångar", "Omsattningstillgangar", "omsattningstillgangar"),
  _grand_total("Summa tillgångar", "Tillgangar", "tillgangar"),
)

K2_BALANSRAKNING_EGET_KAPITAL_SKULDER: tuple[StatementNode, ...] = (
  _section("Eget kapital"),
  _subsection("Bundet eget kapital"),
  _post("Aktiekapital", "Aktiekapital", always_show=True),
  _post("Ej registrerat aktiekapital", "EjRegistreratAktiekapital"),
  _post("Bunden överkursfond", "OverkursfondBunden"),
  _post("Uppskrivningsfond", "Uppskrivningsfond"),
  _post("Reservfond", "Reservfond"),
  _subtotal("Summa bundet eget kapital", "BundetEgetKapital", "bundet_eget_kapital"),
  _subsection("Fritt eget kapital"),
  _post("Överkursfond", "Overkursfond"),
  _post("Balanserat resultat", "BalanseratResultat", always_show=True),
  _post("Årets resultat", "AretsResultatEgetKapital", always_show=True),
  _subtotal("Summa fritt eget kapital", "FrittEgetKapital", "fritt_eget_kapital"),
  _subtotal("Summa eget kapital", "EgetKapital", "eget_kapital"),
  _group(
    "obeskattade_reserver",
    _section("Obeskattade reserver"),
    _post("Periodiseringsfonder", "Periodiseringsfonder"),
    _post("Ackumulerade överavskrivningar", "AckumuleradeOveravskrivningar"),
    _post("Övriga obeskattade reserver", "OvrigaObeskattadeReserver"),
    _subtotal("Summa obeskattade reserver", "ObeskattadeReserver", "obeskattade_reserver"),
  ),
  _group(
    "avsattningar",
    _section("Avsättningar"),
    _post("Avsättningar för pensioner och liknande förpliktelser enligt lag", "AvsattningarPensionerLiknandeForpliktelserEnligtLag"),
    _post("Övriga avsättningar för pensioner och liknande förpliktelser", "OvrigaAvsattningarPensionerLiknandeForpliktelser"),
    _post("Övriga avsättningar", "OvrigaAvsattningar"),
    _subtotal("Summa avsättningar", "Avsattningar", "avsattningar"),
  ),
  _group(
    "langfristiga_skulder",
    _section("Långfristiga skulder"),
    _post("Obligationslån", "Obligationslan"),
    _post("Checkräkningskredit", "CheckrakningskreditLangfristig"),
    _post("Övriga skulder till kreditinstitut", "OvrigaLangfristigaSkulderKreditinstitut"),
    _post("Skulder till koncernföretag", "SkulderKoncernforetagLangfristiga"),
    _post("Skulder till intresseföretag och gemensamt styrda företag", "SkulderIntresseforetagGemensamtStyrdaForetagLangfristiga"),
    _post("Skulder till övriga företag som det finns ett ägarintresse i", "SkulderOvrigaForetagAgarintresseLangfristiga"),
    _post("Övriga skulder", "OvrigaLangfristigaSkulder"),
    _subtotal("Summa långfristiga skulder", "LangfristigaSkulder", "langfristiga_skulder"),
  ),
  _section("Kortfristiga skulder"),
  _post("Förskott från kunder", "ForskottFranKunder"),
  _post("Checkräkningskredit", "CheckrakningskreditKortfristig"),
  _post("Övriga skulder till kreditinstitut", "OvrigaKortfristigaSkulderKreditinstitut"),
  _post("Pågående arbete för annans räkning", "PagaendeArbetenAnnansRakningKortfristigaSkulder"),
  _post("Fakturerad men ej upparbetad intäkt", "FaktureradEjUpparbetadIntakt"),
  _post("Leverantörsskulder", "Leverantorsskulder", always_show=True),
  _post("Växelskulder", "Vaxelskulder"),
  _post("Skulder till koncernföretag", "SkulderKoncernforetagKortfristiga"),
  _post("Skulder till intresseföretag och gemensamt styrda företag", "SkulderIntresseforetagGemensamtStyrdaForetagKortfristiga"),
  _post("Skulder till övriga företag som det finns ett ägarintresse i", "SkulderOvrigaForetagAgarintresseKortfristiga"),
  _post("Skatteskulder", "Skatteskulder"),
  _post("Övriga skulder", "OvrigaKortfristigaSkulder", always_show=True),
  _post("Upplupna kostnader och förutbetalda intäkter", "UpplupnaKostnaderForutbetaldaIntakter"),
  _subtotal("Summa kortfristiga skulder", "KortfristigaSkulder", "kortfristiga_skulder"),
  _grand_total("Summa eget kapital och skulder", "EgetKapitalSkulder", "eget_kapital_skulder"),
)

# K3 AB risbs 2021-10-31 (fbs), in the form's presentation order. K3's own posts (K3 4.3, 29.6, 29.19-29.20, ÅRL bilaga
# 1): balanserade utgifter för utvecklingsarbeten, uppskjuten skattefordran, aktuell skattefordran (the taxonomy spells it
# AktuellSkattefodran), fond för utvecklingsutgifter, fond för verkligt värde, uppskjuten skatteskuld and avsättningar för
# övriga skatter. K2 names that K3 does not use are renamed by the K3 mapping (k3_adapters.py).
K3_BALANSRAKNING_TILLGANGAR: tuple[StatementNode, ...] = (
  _post("Tecknat men ej inbetalt kapital", "TecknatEjInbetaltKapital", indent=False),
  _section("Anläggningstillgångar"),
  _group(
    "immateriella_anlaggningstillgangar",
    _subsection("Immateriella anläggningstillgångar"),
    _post("Balanserade utgifter för utvecklingsarbeten och liknande arbeten", "BalanseradeUtgifterUtvecklingsarbetenLiknandeArbeten"),
    _post("Koncessioner, patent, licenser, varumärken samt liknande rättigheter", "KoncessionerPatentLicenserVarumarkenLiknandeRattigheter"),
    _post("Hyresrätter och liknande rättigheter", "HyresratterLiknandeRattigheter"),
    _post("Goodwill", "Goodwill"),
    _post(
      "Pågående utvecklingsarbeten och förskott avseende immateriella anläggningstillgångar",
      "PagaendeUtvecklingsarbetenForskottImmateriellaAnlaggningstillgangar",
    ),
    _subtotal("Summa immateriella anläggningstillgångar", "ImmateriellaAnlaggningstillgangar", "immateriella_anlaggningstillgangar"),
  ),
  _group(
    "materiella_anlaggningstillgangar",
    _subsection("Materiella anläggningstillgångar"),
    _post("Byggnader och mark", "ByggnaderMark"),
    _post("Maskiner och andra tekniska anläggningar", "MaskinerAndraTekniskaAnlaggningar"),
    _post("Inventarier, verktyg och installationer", "InventarierVerktygInstallationer"),
    _post("Förbättringsutgifter på annans fastighet", "ForbattringsutgifterAnnansFastighet"),
    _post("Pågående nyanläggningar och förskott avseende materiella anläggningstillgångar", "PagaendeNyanlaggningarForskottMateriellaAnlaggningstillgangar"),
    _post("Övriga materiella anläggningstillgångar", "OvrigaMateriellaAnlaggningstillgangar"),
    _subtotal("Summa materiella anläggningstillgångar", "MateriellaAnlaggningstillgangar", "materiella_anlaggningstillgangar"),
  ),
  _group(
    "finansiella_anlaggningstillgangar",
    _subsection("Finansiella anläggningstillgångar"),
    _post("Andelar i koncernföretag", "AndelarKoncernforetag"),
    _post("Fordringar hos koncernföretag", "FordringarKoncernforetagLangfristiga"),
    _post("Andelar i intresseföretag och gemensamt styrda företag", "AndelarIntresseforetagGemensamtStyrdaForetag"),
    _post("Fordringar hos intresseföretag och gemensamt styrda företag", "FordringarIntresseforetagGemensamtStyrdaForetagLangfristiga"),
    _post("Ägarintressen i övriga företag", "AgarintressenOvrigaForetag"),
    _post("Fordringar hos övriga företag som det finns ett ägarintresse i", "FordringarOvrigaForetagAgarintresseLangfristiga"),
    _post("Andra långfristiga värdepappersinnehav", "AndraLangfristigaVardepappersinnehav"),
    _post("Lån till delägare eller närstående", "LanDelagareNarstaende"),
    _post("Uppskjuten skattefordran", "UppskjutenSkattefordran"),
    _post("Andra långfristiga fordringar", "AndraLangfristigaFordringar"),
    _subtotal("Summa finansiella anläggningstillgångar", "FinansiellaAnlaggningstillgangar", "finansiella_anlaggningstillgangar"),
  ),
  _subtotal("Summa anläggningstillgångar", "Anlaggningstillgangar", "anlaggningstillgangar"),
  _section("Omsättningstillgångar"),
  _group(
    "varulager",
    _subsection("Varulager m.m."),
    _post("Råvaror och förnödenheter", "LagerRavarorFornodenheter"),
    _post("Varor under tillverkning", "LagerVarorUnderTillverkning"),
    _post("Färdiga varor och handelsvaror", "LagerFardigaVarorHandelsvaror"),
    _post("Övriga lagertillgångar", "OvrigaLagertillgangar"),
    _post("Pågående arbete för annans räkning", "PagaendeArbetenAnnansRakningOmsattningstillgangar"),
    _post("Förskott till leverantörer", "ForskottTillLeverantorer"),
    _subtotal("Summa varulager m.m.", "VarulagerMm", "varulager"),
  ),
  _subsection("Kortfristiga fordringar"),
  _post("Kundfordringar", "Kundfordringar"),
  _post("Fordringar hos koncernföretag", "FordringarKoncernforetagKortfristiga"),
  _post("Fordringar hos intresseföretag och gemensamt styrda företag", "FordringarIntresseforetagGemensamtStyrdaForetagKortfristiga"),
  _post("Fordringar hos övriga företag som det finns ett ägarintresse i", "FordringarOvrigaforetagAgarintresseKortfristiga"),
  _post("Aktuell skattefordran", "AktuellSkattefodran"),
  _post("Övriga fordringar", "OvrigaFordringarKortfristiga", always_show=True),
  _post("Upparbetad men ej fakturerad intäkt", "UpparbetadEjFaktureradIntakt"),
  _post("Förutbetalda kostnader och upplupna intäkter", "ForutbetaldaKostnaderUpplupnaIntakter"),
  _subtotal("Summa kortfristiga fordringar", "KortfristigaFordringar", "kortfristiga_fordringar"),
  _group(
    "kortfristiga_placeringar",
    _subsection("Kortfristiga placeringar"),
    _post("Andelar i koncernföretag", "AndelarKoncernforetagKortfristiga"),
    _post("Övriga kortfristiga placeringar", "OvrigaKortfristigaPlaceringar"),
    _subtotal("Summa kortfristiga placeringar", "KortfristigaPlaceringar", "kortfristiga_placeringar"),
  ),
  _subsection("Kassa och bank"),
  _post("Kassa och bank", "KassaBankExklRedovisningsmedel", always_show=True),
  _post("Redovisningsmedel", "Redovisningsmedel"),
  _subtotal("Summa kassa och bank", "KassaBank", "kassa_bank"),
  _subtotal("Summa omsättningstillgångar", "Omsattningstillgangar", "omsattningstillgangar"),
  _grand_total("Summa tillgångar", "Tillgangar", "tillgangar"),
)

K3_BALANSRAKNING_EGET_KAPITAL_SKULDER: tuple[StatementNode, ...] = (
  _section("Eget kapital"),
  _subsection("Bundet eget kapital"),
  _post("Aktiekapital", "Aktiekapital", always_show=True),
  _post("Ej registrerat aktiekapital", "EjRegistreratAktiekapital"),
  _post("Bunden överkursfond", "OverkursfondBunden"),
  _post("Uppskrivningsfond", "Uppskrivningsfond"),
  _post("Reservfond", "Reservfond"),
  _post("Fond för utvecklingsutgifter", "FondUtvecklingsutgifter"),
  _subtotal("Summa bundet eget kapital", "BundetEgetKapital", "bundet_eget_kapital"),
  _subsection("Fritt eget kapital"),
  _post("Överkursfond", "Overkursfond"),
  _post("Fond för verkligt värde", "FondVerkligtVarde"),
  _post("Balanserat resultat", "BalanseratResultat", always_show=True),
  _post("Årets resultat", "AretsResultatEgetKapital", always_show=True),
  _subtotal("Summa fritt eget kapital", "FrittEgetKapital", "fritt_eget_kapital"),
  _subtotal("Summa eget kapital", "EgetKapital", "eget_kapital"),
  _group(
    "obeskattade_reserver",
    _section("Obeskattade reserver"),
    _post("Periodiseringsfonder", "Periodiseringsfonder"),
    _post("Ackumulerade överavskrivningar", "AckumuleradeOveravskrivningar"),
    _post("Andra obeskattade reserver", "AndraObeskattadeReserver"),
    _subtotal("Summa obeskattade reserver", "ObeskattadeReserver", "obeskattade_reserver"),
  ),
  _group(
    "avsattningar",
    _section("Avsättningar"),
    _post("Avsättningar för pensioner och liknande förpliktelser enligt lag", "AvsattningarPensionerLiknandeForpliktelserEnligtLag"),
    _post("Övriga avsättningar för pensioner och liknande förpliktelser", "OvrigaAvsattningarPensionerLiknandeForpliktelser"),
    _post("Avsättningar för uppskjutna skatter", "UppskjutenSkatteskuld"),
    _post("Avsättningar för övriga skatter", "AvsattningarOvrigSkatt"),
    _post("Övriga avsättningar", "OvrigaAvsattningar"),
    _subtotal("Summa avsättningar", "Avsattningar", "avsattningar"),
  ),
  _group(
    "langfristiga_skulder",
    _section("Långfristiga skulder"),
    _post("Obligationslån", "Obligationslan"),
    _post("Checkräkningskredit", "CheckrakningskreditLangfristig"),
    _post("Övriga skulder till kreditinstitut", "OvrigaLangfristigaSkulderKreditinstitut"),
    _post("Skulder till koncernföretag", "SkulderKoncernforetagLangfristiga"),
    _post("Skulder till intresseföretag och gemensamt styrda företag", "SkulderIntresseforetagGemensamtStyrdaForetagLangfristiga"),
    _post("Skulder till övriga företag som det finns ett ägarintresse i", "SkulderOvrigaForetagAgarintresseLangfristiga"),
    _post("Övriga skulder", "OvrigaLangfristigaSkulder"),
    _subtotal("Summa långfristiga skulder", "LangfristigaSkulder", "langfristiga_skulder"),
  ),
  _section("Kortfristiga skulder"),
  _post("Checkräkningskredit", "CheckrakningskreditKortfristig"),
  _post("Övriga skulder till kreditinstitut", "OvrigaKortfristigaSkulderKreditinstitut"),
  _post("Förskott från kunder", "ForskottFranKunder"),
  _post("Pågående arbete för annans räkning", "PagaendeArbetenAnnansRakningKortfristigaSkulder"),
  _post("Leverantörsskulder", "Leverantorsskulder", always_show=True),
  _post("Växelskulder", "Vaxelskulder"),
  _post("Skulder till koncernföretag", "SkulderKoncernforetagKortfristiga"),
  _post("Skulder till intresseföretag och gemensamt styrda företag", "SkulderIntresseforetagGemensamtStyrdaForetagKortfristiga"),
  _post("Skulder till övriga företag som det finns ett ägarintresse i", "SkulderOvrigaForetagAgarintresseKortfristiga"),
  _post("Skatteskulder", "Skatteskulder"),
  _post("Övriga skulder", "OvrigaKortfristigaSkulder", always_show=True),
  _post("Fakturerad men ej upparbetad intäkt", "FaktureradEjUpparbetadIntakt"),
  _post("Upplupna kostnader och förutbetalda intäkter", "UpplupnaKostnaderForutbetaldaIntakter"),
  _subtotal("Summa kortfristiga skulder", "KortfristigaSkulder", "kortfristiga_skulder"),
  _grand_total("Summa eget kapital och skulder", "EgetKapitalSkulder", "eget_kapital_skulder"),
)


def _post_label_in(nodes: Iterable[StatementNode], concept: str) -> str | None:
  for node in nodes:
    if isinstance(node, PostNode) and node.concept == concept:
      return node.label
    if isinstance(node, GroupNode) and (label := _post_label_in(node.children, concept)):
      return label
  return None


def k2_asset_post_label(concept: str) -> str | None:
  """The label the K2 balance sheet prints an asset post with: the note on a post carries the same name. None for a
  concept that is no asset post."""
  return _post_label_in(K2_BALANSRAKNING_TILLGANGAR, concept)


def k3_asset_post_label(concept: str) -> str | None:
  """The label the K3 balance sheet prints an asset post with, or None."""
  return _post_label_in(K3_BALANSRAKNING_TILLGANGAR, concept)


# What an ekonomisk förening's equity does not hold: no shares, no överkursfond.
_NOT_IN_A_FORENING = {"EjRegistreratAktiekapital", "OverkursfondBunden", "Overkursfond", "FondUtvecklingsutgifter"}


def forening_equity_and_liabilities(rows: Sequence[StatementNode]) -> tuple[StatementNode, ...]:
  """The equity and liabilities list of an ekonomisk förening: medlemsinsatser and förlagsinsatser each on their own under
  bundet eget kapital (ÅRL 3 kap. 10 b §), in the place of the share capital."""
  result: list[StatementNode] = []
  for row in rows:
    if isinstance(row, PostNode) and row.concept == "Aktiekapital":
      result += [_post("Medlemsinsatser", "Medlemsinsatser", always_show=True), _post("Förlagsinsatser", "Forlagsinsatser")]
    elif not (isinstance(row, PostNode) and row.concept in _NOT_IN_A_FORENING):
      result.append(row)
  return tuple(result)


def statement_concepts(rows: Iterable[StatementNode]) -> list[str]:
  """Every concept a row list tags, for registry checks in tests."""
  concepts: list[str] = []
  for row in rows:
    if isinstance(row, GroupNode):
      concepts += statement_concepts(row.children)
    elif not isinstance(row, HeadingNode):
      concepts.append(row.concept)
  return concepts


def _has_amount(amount: ConceptAmount | None) -> bool:
  """Whether an amount is worth a row: non-zero in either year."""
  return amount is not None and bool(amount.current or amount.previous)


_NO_AMOUNT = ConceptAmount(Decimal(0))

# A row a document prints, with its amount (None on a heading): no group left, no empty post.
type PrintedRow = tuple[HeadingNode, None] | tuple[PostNode | SumNode, ConceptAmount]


def printed_rows(rows: Iterable[StatementNode], amounts: Mapping[str, ConceptAmount], totals: StatementTotals) -> list[PrintedRow]:
  """What a row list prints for these amounts: the one reading of the hide rules."""
  printed: list[PrintedRow] = []
  for row in rows:
    match row:
      case GroupNode():
        if _has_amount(getattr(totals, row.show_if)):
          printed += printed_rows(row.children, amounts, totals)
      case HeadingNode():
        printed.append((row, None))
      case SumNode():
        printed.append((row, getattr(totals, row.total)))
      case PostNode():
        amount = amounts.get(row.concept)
        if row.always_show or _has_amount(amount):
          printed.append((row, amount or _NO_AMOUNT))
  return printed


def render_statement_rows(
  writer: FactWriter, rows: Iterable[StatementNode], amounts: Mapping[str, ConceptAmount], totals: StatementTotals, ctx: YearContexts
) -> list[str]:
  """A row list as table rows."""
  rendered: list[str] = []
  for row, amount in printed_rows(rows, amounts, totals):
    if isinstance(row, HeadingNode):
      rendered.append(section_row(row.label, row.level))
    elif amount is not None:
      indent, row_class = (row.indent, None) if isinstance(row, PostNode) else (False, row.row_class)
      rendered.append(money_row(writer, row.label, row.concept, amount, ctx, display_minus=row.display_minus, indent=indent, row_class=row_class))
  return rendered


def statement_head(title: str, current: str, previous: str) -> str:
  """Header row: title and the two column labels."""
  return el("tr", {}, el("th", {}, escape_text(title)) + num_head(escape_text(current)) + num_head(escape_text(previous)))


def render_statements(
  writer: FactWriter,
  ixbrl: IxbrlArsredovisningInput,
  records: IxbrlStatementRecords,
  ctx: Ctx,
  *,
  resultatrakning: Iterable[StatementNode],
  tillgangar: Iterable[StatementNode],
  eget_kapital_skulder: Iterable[StatementNode],
) -> list[str]:
  """The pages of the resultaträkning and the balansräkning. Assets and equity/liabilities each get their own sheet: together they
  overflow one A4 page and the tail would print without a page header."""
  period, previous = ixbrl["period"], ixbrl["previous_period"]
  year = YearContexts(ctx.period0, ctx.period1)
  balance = YearContexts(ctx.balans0, ctx.balans1)

  def statement(heading: str, head: str, rows: list[str]) -> str:
    return el("h2", {}, heading) + el("table", {}, "".join([head, *rows]))

  def balance_head(title: str) -> str:
    return statement_head(title, period["end"], previous["end"] if previous else "")

  return [
    statement(
      "Resultaträkning",
      statement_head("Resultaträkning (kr)", fmt_range(period), fmt_range(previous) if previous else ""),
      render_statement_rows(writer, resultatrakning, records.rr, records.totals, year),
    ),
    statement(
      "Balansräkning",
      balance_head("Balansräkning: Tillgångar (kr)"),
      render_statement_rows(writer, tillgangar, records.br, records.totals, balance),
    ),
    statement(
      "Balansräkning",
      balance_head("Balansräkning: Eget kapital och skulder (kr)"),
      render_statement_rows(writer, eget_kapital_skulder, records.br, records.totals, balance),
    ),
  ]
