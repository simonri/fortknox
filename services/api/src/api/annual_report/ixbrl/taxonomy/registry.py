"""Typed access to the generated taxonomy concept registries (src/lib/bokslut/ixbrl/taxonomy/registry.ts).

The registry JSON is generated from the official taxonomy material by `api.cli ledger generate-taxonomy-registry`: never edit it by
hand (its --check fails on a stale file). Taxonomy versions are data, not code: each version is its own generated file, selected
through entry_points.py, so a new generation ships as a new registry without touching the older ones."""

import json
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

_GENERATED = Path(__file__).parent / "generated"

# K3 AB 2021-10-31 as revised 2026-08-31, generated from the taxonomy package: only concepts of the forms the risbs entry point
# imports.
_REGISTRY_IDS = ("k2-ab-2024-09-12", "k3-ab-2021-10-31")


@dataclass(frozen=True, slots=True)
class TaxonomyConcept:
  # Namespace prefix ("se-gen-base"); its URI is the entry point's.
  ns: str
  # Official Standardrubrik presentation label.
  label: str
  abstract: bool
  data_type: str | None
  balance: Literal["debit", "credit"] | None
  period_type: Literal["duration", "instant"] | None
  kind: Literal["item", "tuple"]
  sections: tuple[str, ...]
  # Allowed values when the schema restricts the string to an enumeration (fastställelseintyg sentences, företrädarroll).
  enumeration: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class TaxonomyTupleMember:
  name: str
  ns: str
  required: bool


@dataclass(frozen=True, slots=True)
class TaxonomyTuple:
  ns: str
  members: tuple[TaxonomyTupleMember, ...]

  def order_of(self, member: str) -> str:
    """The `order` attribute of a member: its place in the content model, the first for a member the tuple does not hold."""
    return f"{next((index for index, each in enumerate(self.members) if each.name == member), 0) + 1}.0"


@dataclass(frozen=True, slots=True)
class TaxonomyRegistry:
  taxonomy: str
  version: str
  revision: str
  concept_count: int
  tuple_count: int
  concepts: dict[str, TaxonomyConcept]
  tuples: dict[str, TaxonomyTuple]


@cache
def _load(registry_id: str) -> TaxonomyRegistry:
  data = json.loads((_GENERATED / f"{registry_id}.json").read_text())
  meta = data["_meta"]
  return TaxonomyRegistry(
    taxonomy=meta["taxonomy"],
    version=meta["version"],
    revision=meta["revision"],
    concept_count=meta["conceptCount"],
    tuple_count=meta["tupleCount"],
    concepts={
      name: TaxonomyConcept(
        ns=concept["ns"],
        label=concept["label"],
        abstract=concept["abstract"],
        data_type=concept["dataType"],
        balance=concept["balance"],
        period_type=concept["periodType"],
        kind=concept["kind"],
        sections=tuple(concept["sections"]),
        enumeration=tuple(concept["enumeration"]) if "enumeration" in concept else None,
      )
      for name, concept in data["concepts"].items()
    },
    tuples={
      name: TaxonomyTuple(each["ns"], tuple(TaxonomyTupleMember(m["name"], m["ns"], m["required"]) for m in each["members"]))
      for name, each in data["tuples"].items()
    },
  )


def get_registry(registry_id: str) -> TaxonomyRegistry:
  if registry_id not in _REGISTRY_IDS:
    raise ValueError(f'Unknown taxonomy registry "{registry_id}": known: {", ".join(_REGISTRY_IDS)}')
  return _load(registry_id)


def get_concept(registry: TaxonomyRegistry, name: str) -> TaxonomyConcept | None:
  return registry.concepts.get(name)


def must_get_concept(registry: TaxonomyRegistry, name: str) -> TaxonomyConcept:
  """Raises on an unknown concept. The document builder uses this for every fact it emits, so a mistyped element name fails
  generation instead of producing an instance Bolagsverket rejects with 4001/4008."""
  concept = registry.concepts.get(name)
  if concept is None:
    raise ValueError(f'Concept "{name}" not in taxonomy {registry.taxonomy} {registry.version}')
  return concept
