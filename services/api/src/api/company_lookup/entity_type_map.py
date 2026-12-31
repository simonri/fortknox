"""TIC/Bolagsverket legal forms to our entity types (src/lib/company-lookup/entity-type-map.ts). map_entity_type is ported early for
own_firm; mapSetupEntityType, mapPlannedLegalForm and plannedLegalFormOfSnapshot are company_lookup.api.03's.

Strict (not substring) matching avoids misclassifications like "Enskild stiftelse" as enskild_firma, which would provision with K1 and
kontantmetoden defaults: an ML/BFL correctness risk. Extend only with values whose bookkeeping regime is known to match."""

from api.common.zod import js_trim
from api.companies.service import EntityType

# Publikt aktiebolag follows the same regime (K2/K3) and VAT treatment as a privat AB. Bankaktiebolag and Försäkringsaktiebolag follow
# FFFS and need manual setup, so they are left out. Stiftelse and trossamfund are not mapped: their equity, tax forms and reporting
# frameworks differ. A bostadsrättsförening is an ekonomisk förening by law (BRL 1 kap. 2 §) with its own equity, framework (K3 kapitel
# 38) and filings, so it is never mapped to ekonomisk_forening.
_VALUES: dict[str, EntityType] = {
  "ab": "aktiebolag",
  "aktiebolag": "aktiebolag",
  "publikt aktiebolag": "aktiebolag",
  "ef": "enskild_firma",
  "enskild firma": "enskild_firma",
  "enskild näringsidkare": "enskild_firma",
  "ideell förening": "ideell_forening",
  "ideell forening": "ideell_forening",
  "ideella föreningar": "ideell_forening",
  "ekonomisk förening": "ekonomisk_forening",
  "ekonomisk forening": "ekonomisk_forening",
  "ekonomiska föreningar": "ekonomisk_forening",
  "bostadsrättsförening": "bostadsrattsforening",
  "bostadsrattsforening": "bostadsrattsforening",
  "brf": "bostadsrattsforening",
}


def map_entity_type(tic_type: str | None) -> EntityType | None:
  return _VALUES.get(js_trim(tic_type).lower()) if tic_type else None
