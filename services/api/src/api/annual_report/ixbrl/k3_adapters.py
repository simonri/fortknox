"""The report data in the shapes the K3 taxonomy names (src/lib/bokslut/ixbrl/k3-adapters.ts). closing.api.06 ports the
equity and cash flow inputs beside the renames."""

from collections.abc import Mapping
from decimal import Decimal

from api.annual_report.ixbrl.k2_mapper import ConceptAmount, ConceptAmounts

_ZERO = Decimal(0)

# K2 names that K3 does not use (se-gen-base 2021-10-31), per statement.
K3_RR_RENAMES = {"OvrigaBokslutsdispositioner": "AndraBokslutsdispositioner"}
K3_BR_RENAMES = {
  "OvrigaObeskattadeReserver": "AndraObeskattadeReserver",
  "ForskottImmateriellaAnlaggningstillgangar": "PagaendeUtvecklingsarbetenForskottImmateriellaAnlaggningstillgangar",
}


def _add_amounts(a: ConceptAmount | None, b: ConceptAmount) -> ConceptAmount:
  if a is None:
    return b
  previous = None if a.previous is None and b.previous is None else (a.previous or _ZERO) + (b.previous or _ZERO)
  return ConceptAmount(a.current + b.current, previous)


def _renamed(amounts: ConceptAmounts, renames: Mapping[str, str]) -> ConceptAmounts:
  out: ConceptAmounts = {}
  for concept, amount in amounts.items():
    target = renames.get(concept, concept)
    out[target] = _add_amounts(out.get(target), amount)
  return out


def k3_concept_amounts(rr: ConceptAmounts, br: ConceptAmounts) -> tuple[ConceptAmounts, ConceptAmounts]:
  """The RR and BR amounts under K3's own concept names."""
  return _renamed(rr, K3_RR_RENAMES), _renamed(br, K3_BR_RENAMES)
