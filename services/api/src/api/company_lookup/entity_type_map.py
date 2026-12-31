"""TIC/Bolagsverket legal forms to our entity types (port of src/lib/company-lookup/entity-type-map.ts).

Strict (not substring) matching avoids misclassifications like "Enskild stiftelse" as enskild_firma, which would provision with K1 and
kontantmetoden defaults: an ML/BFL correctness risk. Extend only with values whose bookkeeping regime is known to match."""

from collections.abc import Mapping
from typing import Any, Final

from api.common.zod import js_trim
from api.companies.entity_type import is_entity_type_creatable, planned_legal_forms
from api.companies.forms import PlannedLegalForm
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


def map_setup_entity_type(tic_type: str | None) -> EntityType | None:
  """The form a lookup may prefill for automatic setup: map_entity_type narrowed to the forms this deployment can create, so the journey
  falls through to the form picker instead of prefilling one the create path refuses at the last step."""
  mapped = map_entity_type(tic_type)
  return mapped if mapped and is_entity_type_creatable(mapped) else None


# Registry spellings of the forms that are scoped but not creatable, by their future code. The journey stops on them ("stöds inte ännu")
# instead of showing the picker, so nobody registers the nearest supported form and gets the wrong equity chart. "Annan stiftelse" and
# "Familjestiftelse" are TIC's stiftelse categories.
_PLANNED_FORM_VALUES: Final[Mapping[str, frozenset[str]]] = {
  "samfallighetsforening": frozenset({"samfällighetsförening", "samfallighetsforening", "samfällighet"}),
  "stiftelse": frozenset({"stiftelse", "annan stiftelse", "familjestiftelse", "stiftelser"}),
  # SCB's legal form 31 names both in one code; it stops as a handelsbolag.
  "handelsbolag": frozenset({"handelsbolag", "hb", "handelsbolag eller kommanditbolag"}),
  "kommanditbolag": frozenset({"kommanditbolag", "kb"}),
}


def map_planned_legal_form(tic_type: str | None) -> PlannedLegalForm | None:
  """The planned form a registry type names, or None. Never a creatable form."""
  if not tic_type:
    return None
  normalized = js_trim(tic_type).lower()
  return next((planned for planned in planned_legal_forms() if normalized in _PLANNED_FORM_VALUES.get(planned.code, ())), None)


def planned_legal_form_of_snapshot(snapshot: Any) -> PlannedLegalForm | None:
  """The planned form a cached registry snapshot (companies.tic_snapshot) names, or None. Such a company was set up as the nearest supported
  form, so its settings show the registry's form beside its own (PH 237)."""
  legal_entity_type = snapshot.get("legalEntityType") if isinstance(snapshot, Mapping) else None
  return map_planned_legal_form(legal_entity_type) if isinstance(legal_entity_type, str) else None
