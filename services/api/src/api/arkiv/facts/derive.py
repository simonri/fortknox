"""Facts an extracted record asserts (port of src/lib/arkiv/facts/derive.ts), from its settled fields only. A field under review
or rejected by a check asserts nothing until a person settles it. Pure: the store assigns subject ids and writes."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, TypedDict

from api.arkiv.predicates import FIELD_PREDICATES, PREDICATES, FactSubjectKind
from api.documents.extract.fields import js_string_of


class FieldEvidence(TypedDict):
  field: str
  page: int | None
  quote: str | None


@dataclass(frozen=True, slots=True)
class FactDraft:
  subject_kind: FactSubjectKind
  predicate: str
  value: Any
  value_text: str
  single_valued: bool
  valid_from: str | None
  valid_to: str | None
  evidence: FieldEvidence


def derive_facts(*, schema_type: str, payload: Mapping[str, Any], review_fields: Collection[str]) -> list[FactDraft]:
  def settled(name: str | None) -> Any:
    field = payload.get(name) if name else None
    return field.get("normalized") if field and name not in review_fields else None

  def day(name: str | None) -> str | None:
    value = settled(name)
    return value if isinstance(value, str) else None

  drafts = []
  for mapping in FIELD_PREDICATES.get(schema_type, []):
    field = mapping["field"]
    value = settled(field)
    if value is None:
      continue
    definition = PREDICATES[mapping["predicate"]]
    drafts.append(
      FactDraft(
        subject_kind=definition.subject,
        predicate=definition.predicate,
        value=value,
        value_text=js_string_of(value),
        single_valued=definition.single_valued,
        valid_from=day(mapping.get("validFromField")),
        valid_to=day(mapping.get("validToField")),
        evidence={"field": field, "page": payload[field].get("page"), "quote": payload[field].get("quote")},
      )
    )
  return drafts
