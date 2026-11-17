"""Parties: what to ask SCB for a party without an org number (port of src/lib/parties/registry-search.ts, ported
early by parties.api.01).

The search is planned from the name candidates read out of the party's name and its voucher texts: Swedish legal
persons first, the cleaned head last, and nothing at all when the best reading is a foreign company, which SCB cannot
hold.
"""

from dataclasses import dataclass
from typing import Any

from api.common.zod import js_trim
from api.parties.name_extract import NameCandidate, extract_name_candidates
from api.parties.scb.client import name_query

MAX_REGISTRY_QUERIES = 3


@dataclass(slots=True)
class RegistryQueryPlan:
  # Queries worth trying, best first. Empty when the party looks foreign.
  queries: list[str]
  # The best reading of the counterpart when it is not a Swedish legal person ({name, legalForm?, country?}).
  foreign: dict[str, Any] | None
  candidates: list[NameCandidate]


def needs_model_reading(plan: RegistryQueryPlan) -> bool:
  """True when nothing in the texts anchored a name: only cleaned heads remain."""
  return plan.foreign is None and all(c.source == "head" for c in plan.candidates)


def _utf16_len(s: str) -> int:
  return len(s.encode("utf-16-le", "surrogatepass")) // 2


def plan_registry_queries(*, legal_name: str | None, display_name: str, voucher_texts: list[str]) -> RegistryQueryPlan:
  texts = [t for t in [legal_name, display_name, *voucher_texts] if t and len(js_trim(t)) > 0]
  seen: set[str] = set()
  candidates: list[NameCandidate] = []
  for text in texts:
    for c in extract_name_candidates(text):
      k = c.name.lower()
      if k in seen:
        continue
      seen.add(k)
      candidates.append(c)
  swedish_form = [c for c in candidates if c.source == "legal_form" and not c.foreign]
  foreign_anchored = [c for c in candidates if c.foreign and c.source != "head"]
  foreign = foreign_anchored[0] if not swedish_form and foreign_anchored else None
  ordered = (
    []
    if foreign
    else [*swedish_form, *(c for c in candidates if c.source != "legal_form" and not c.foreign), *(c for c in candidates if c.source == "head")]
  )
  queries: list[str] = []
  for c in ordered:
    q = name_query(c.name)
    if _utf16_len(q) < 2 or q in queries:
      continue
    queries.append(q)
    if len(queries) >= MAX_REGISTRY_QUERIES:
      break
  reading: dict[str, Any] | None = None
  if foreign is not None:
    reading = {"name": foreign.name}
    if foreign.legal_form:
      reading["legalForm"] = foreign.legal_form
    if foreign.country:
      reading["country"] = foreign.country
  return RegistryQueryPlan(queries=queries, foreign=reading, candidates=candidates)
