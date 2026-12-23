"""What a producer saw when it posted: the evidence of a business event (port of src/lib/posting/evidence.ts).

Small and closed, like link evidence (link_basis.py): every field is optional and nothing else is allowed, so a reader
can rely on the shape. References only, never names or personal data: the records they point at carry those, under their
own retention and erasure rules.
"""

import re
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict, cast

from api.bookkeeping.link_basis import _EVIDENCE_FIELDS as LINK_EVIDENCE_FIELDS
from api.bookkeeping.link_basis import LinkBasis, LinkEvidence, _text, _uuid, is_link_basis
from api.common.js_json import js_stringify

# The largest serialised evidence the database accepts (business_events_evidence_check).
MAX_BUSINESS_EVENT_EVIDENCE_BYTES = 2000

_MAX_SAFE_INTEGER = 2**53 - 1
_SHA256 = re.compile(r"[0-9a-f]{64}")


class BusinessEventEvidence(TypedDict):
  # The underlag (document_attachments row) the producer saw pinned.
  document_id: NotRequired[str]
  # The inbox item the posting started from.
  inbox_item_id: NotRequired[str]
  # The suggestion acted on (suggestion_log proposal id).
  proposal_id: NotRequired[str]
  # The booking template the lines came from.
  template_id: NotRequired[str]
  # The learned counterparty template the lines came from.
  counterparty_template_id: NotRequired[str]
  # The mapping rule the lines came from.
  rule_id: NotRequired[str]
  # Why the record and its verifikat are linked, and the link evidence recorded with that basis.
  link_basis: NotRequired[LinkBasis]
  link_evidence: NotRequired[LinkEvidence]
  # Money into or out of the business, for a bank line.
  direction: NotRequired[Literal["in", "out"]]
  # The SHA-256 of the file an import job read (sie_imports.file_hash), never its name or path.
  file_hash: NotRequired[str]
  # How many verifikat an import job posted, its IB and migration adjustment included.
  voucher_count: NotRequired[int]


def _link_evidence(value: Any) -> bool:
  return isinstance(value, Mapping) and all(key in LINK_EVIDENCE_FIELDS and LINK_EVIDENCE_FIELDS[key](v) for key, v in value.items())


def _count(value: Any) -> bool:
  if isinstance(value, bool) or not isinstance(value, int | float):
    return False
  return 0 <= value <= _MAX_SAFE_INTEGER and value == int(value)


# BusinessEventEvidenceSchema's fields.
_FIELDS: dict[str, Callable[[Any], bool]] = {
  "document_id": _uuid,
  "inbox_item_id": _uuid,
  "proposal_id": _text(120),
  "template_id": _text(120),
  "counterparty_template_id": _uuid,
  "rule_id": _uuid,
  "link_basis": is_link_basis,
  "link_evidence": _link_evidence,
  "direction": lambda value: isinstance(value, str) and value in ("in", "out"),
  "file_hash": lambda value: isinstance(value, str) and _SHA256.fullmatch(value) is not None,
  "voucher_count": _count,
}


def clean_business_event_evidence(raw: Mapping[str, Any] | None) -> BusinessEventEvidence:
  """cleanBusinessEventEvidence: valid fields only, never raises. A value the schema refuses is dropped field by field,
  because the posting is the bookkeeping and the evidence only describes it. An object over the cap keeps its references
  and drops the nested link evidence, then everything, rather than failing the write."""
  kept = {key: value for key, value in (raw or {}).items() if value is not None and key in _FIELDS and _FIELDS[key](value)}
  score = kept.get("link_evidence", {}).get("score")
  if isinstance(score, Decimal):
    kept["link_evidence"] = {**kept["link_evidence"], "score": float(score)}
  if jsonb_text_bytes(kept) <= MAX_BUSINESS_EVENT_EVIDENCE_BYTES:
    return cast(BusinessEventEvidence, kept)
  kept.pop("link_evidence", None)
  if jsonb_text_bytes(kept) <= MAX_BUSINESS_EVENT_EVIDENCE_BYTES:
    return cast(BusinessEventEvidence, kept)
  return {}


def jsonb_text_bytes(value: Any) -> int:
  """jsonbTextBytes: octet_length(value::text) as Postgres computes it for a jsonb value, the JSON text plus the space
  jsonb prints after every ':' and ','. The CHECK counts that text, so a compact count would let an object through here
  that the database refuses."""
  return len(js_stringify(value).encode()) + _separators(value)


def _separators(value: Any) -> int:
  if isinstance(value, list | tuple):
    return max(0, len(value) - 1) + sum(_separators(v) for v in value)
  if isinstance(value, Mapping):
    return len(value) + max(0, len(value) - 1) + sum(_separators(v) for v in value.values())
  return 0
