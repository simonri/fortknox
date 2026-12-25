"""Taxonomy entry points Bolagsverket's inlämningstjänst accepts (src/lib/bokslut/ixbrl/taxonomy/entry-points.ts).

An entry point fixes three things for a generated instance document:

1. The schemaRefs: the årsredovisning report and the fastställelseintyg "COA" report, exactly as in the official examples (allowed
   ÅR/FI/RB combinations per the "kombinationer taxonomirapporter" v1.4 list).
2. The xmlns prefix to namespace URI map. The 2024-09-12 K2 generation still uses the 2021-10-31 base-concept namespaces
   (se-gen-base, se-cd-base, se-mem-base): verified against the entry-point XSD import chain in
   taxonomi-paket-2024-09-12_rev20250312.zip.
3. Which generated concept registry validates the emitted facts.

Shipped: K2 AB risbs 2024-09-12 (full RR and BR, matching the PDF layout) and K3 AB risbs 2021-10-31 (the same layout under K3, its
registry generated from the 2026-08-31 taxonomy package). Which one a company files under is resolve_entry_point's call."""

from dataclasses import dataclass
from typing import Literal

from api.companies.accounting_framework import AccountingFramework

type Uppstallningsform = Literal["risbs", "risab", "raibs", "raiab", "full"]


@dataclass(frozen=True)
class XbrlUnit:
  id: str
  measure: str


@dataclass(frozen=True)
class TaxonomyEntryPoint:
  id: str
  regelverk: Literal["K2", "K3"]
  foretagsform: Literal["AB"]
  uppstallningsform: Uppstallningsform
  # Version directory of the ÅR taxonomy, e.g. "2024-09-12".
  taxonomy_version: str
  # Version of the fastställelseintyg (COA) taxonomy.
  faststallelseintyg_version: str
  # link:schemaRef hrefs, in document order.
  schema_refs: tuple[str, ...]
  # xmlns declarations for the <html> root, prefix to URI, in document order.
  namespaces: dict[str, str]
  registry_id: str
  # The unit of medelantal anställda, declared beyond SEK and procent: each framework's examples count it in a unit of their own
  # datatype namespace (official K2 example 1; official K3 example 3, 2021).
  antal_anstallda: XbrlUnit


_COA_SCHEMA = "http://xbrl.taxonomier.se/se/fr/gaap/coa/rplc/2020-12-01/se-coa-rplc-2020-12-01.xsd"
_BASE_NAMESPACES = {
  "ix": "http://www.xbrl.org/2013/inlineXBRL",
  "xbrli": "http://www.xbrl.org/2003/instance",
  "link": "http://www.xbrl.org/2003/linkbase",
  "xlink": "http://www.w3.org/1999/xlink",
  "iso4217": "http://www.xbrl.org/2003/iso4217",
  "ixt": "http://www.xbrl.org/inlineXBRL/transformation/2010-04-20",
  "se-gen-base": "http://www.taxonomier.se/se/fr/gen-base/2021-10-31",
  "se-cd-base": "http://www.taxonomier.se/se/fr/cd-base/2021-10-31",
  "se-mem-base": "http://www.taxonomier.se/se/fr/mem-base/2021-10-31",
  "se-bol-base": "http://www.bolagsverket.se/se/fr/comp-base/2020-12-01",
}

K2_AB_RISBS_2024_09_12 = TaxonomyEntryPoint(
  id="k2-ab-risbs-2024-09-12",
  regelverk="K2",
  foretagsform="AB",
  uppstallningsform="risbs",
  taxonomy_version="2024-09-12",
  faststallelseintyg_version="2020-12-01",
  schema_refs=("http://xbrl.taxonomier.se/se/fr/gaap/k2-all/ab/risbs/2024-09-12/se-k2-ab-risbs-2024-09-12.xsd", _COA_SCHEMA),
  namespaces={
    **_BASE_NAMESPACES,
    "se-gaap-ext": "http://www.taxonomier.se/se/fr/gaap/gaap-ext/2024-09-12",
    "se-k2-type": "http://www.taxonomier.se/se/fr/k2/datatype",
  },
  registry_id="k2-ab-2024-09-12",
  antal_anstallda=XbrlUnit("antal-anstallda", "se-k2-type:AntalAnstallda"),
)

# The current K3 AB version: taxonomier.se revised it 2026-08-31 in place, so the schemaRef is unchanged. Namespaces as in
# Bolagsverket's official K3 example 3 (2021). The entry point imports the forms fcd, fdr, fscie, fisbn, fbs, fcf, fdisc and fsign;
# its registry holds exactly their concepts.
K3_AB_RISBS_2021_10_31 = TaxonomyEntryPoint(
  id="k3-ab-risbs-2021-10-31",
  regelverk="K3",
  foretagsform="AB",
  uppstallningsform="risbs",
  taxonomy_version="2021-10-31",
  faststallelseintyg_version="2020-12-01",
  schema_refs=("http://xbrl.taxonomier.se/se/fr/gaap/k3/risbs/2021-10-31/se-k3-risbs-2021-10-31.xsd", _COA_SCHEMA),
  namespaces={
    **_BASE_NAMESPACES,
    "se-gaap-ext": "http://www.taxonomier.se/se/fr/gaap/gaap-ext/2021-10-31",
    "se-k3-type": "http://www.taxonomier.se/se/fr/k3/datatype",
  },
  registry_id="k3-ab-2021-10-31",
  antal_anstallda=XbrlUnit("antal-personer", "se-k3-type:AntalPersoner"),
)

_ENTRY_POINTS = {entry_point.id: entry_point for entry_point in (K2_AB_RISBS_2024_09_12, K3_AB_RISBS_2021_10_31)}


def get_entry_point(entry_point_id: str) -> TaxonomyEntryPoint:
  entry_point = _ENTRY_POINTS.get(entry_point_id)
  if entry_point is None:
    raise ValueError(f'Unknown taxonomy entry point "{entry_point_id}": known: {", ".join(_ENTRY_POINTS)}')
  return entry_point


# What a K3 caller is told while the K3 iXBRL document is switched off (FORTKNOX_K3_IXBRL_ENABLED): what is possible and what is
# not, never a pointer to a paper flow that is not open for K3 either.
K3_IXBRL_DISABLED_MESSAGE = (
  "Fortknox skapar ännu inget iXBRL-dokument för K3-årsredovisningar och kan inte lämna in dem digitalt. "
  + "K3-dokumentet finns som PDF för granskning; inlämningen öppnas när K3-dokumentet har granskats och godkänts."
)


def resolve_entry_point(framework: AccountingFramework, *, k3_enabled: bool = False) -> TaxonomyEntryPoint:
  """The entry point a company files under: K2 AB risbs, or K3 AB risbs while the K3 iXBRL document is switched on. Off, a K3
  company gets an error the web can show instead of a document."""
  if framework == "k2":
    return K2_AB_RISBS_2024_09_12
  if k3_enabled:
    return K3_AB_RISBS_2021_10_31
  raise ValueError(K3_IXBRL_DISABLED_MESSAGE)
