"""Two readings become one record (port of src/lib/documents/extract/merge.ts). Agreement settles a field;
disagreement, a value only one reading found, a value that does not parse, or a failed check sends that field (never
the whole document) to a person. The model's own confidence is never asked for.
"""

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.common.invariants.org_number import is_valid_org_number
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.documents.extract.fields import (
  ExtractedField,
  FieldKind,
  Payload,
  Reading,
  Scalar,
  is_number,
  js_number_of,
  js_string_of,
  normalize_value,
  values_agree,
)
from api.documents.extract.schemas import ExtractionSchemaDef
from api.money import to_double

type CheckCode = Literal["required", "orgnr_luhn", "non_negative", "percent_range", "date_order", "audit"]


class CheckFailure(TypedDict):
  check: CheckCode
  field: str


@dataclass
class MergeResult:
  payload: Payload
  # Failed checks; empty when every check passed.
  checks: list[CheckFailure] = field(default_factory=list)
  # Fields a person must settle.
  review_fields: list[str] = field(default_factory=list)


type Settlement = Literal["agreed", "one_reading", "unparsed", "disagreed"]

# Numbers as the record stores them (JSON numbers; Decimal so the payload holds no float).
CONFIDENCE: dict[Settlement, Decimal] = {"agreed": Decimal(1), "one_reading": Decimal("0.5"), "unparsed": Decimal("0.4"), "disagreed": Decimal("0.3")}

# Date fields that must not come before another, as (earlier, later).
DATE_ORDER: list[tuple[str, str]] = [
  ("starts_on", "ends_on"),
  ("disbursed_on", "maturity_on"),
]


def merge_readings(definition: ExtractionSchemaDef, a: dict[str, Any], b: dict[str, Any]) -> MergeResult:
  payload: Payload = {}
  review: set[str] = set()
  for f in definition["fields"]:
    readings = [_to_reading(a.get(f["name"])), _to_reading(b.get(f["name"]))]
    normalized = [normalize_value(f["kind"], readings[0]["value"]), normalize_value(f["kind"], readings[1]["value"])]
    settlement = _settle(f["kind"], readings, normalized)
    # Cite the reading that found a value, reading A when both did.
    cited = readings[1] if readings[0]["value"] is None and readings[1]["value"] is not None else readings[0]
    payload[f["name"]] = ExtractedField(
      value=cited["value"],
      normalized=normalized[0] if normalized[0] is not None else normalized[1],
      page=cited["page"],
      quote=cited["quote"],
      bbox=None,
      confidence=CONFIDENCE[settlement],
      method="consensus" if settlement == "agreed" else "single_reading",
      readings=readings,
    )
    if settlement != "agreed":
      review.add(f["name"])
  checks = run_checks(definition, payload)
  for c in checks:
    review.add(c["field"])
  return MergeResult(payload=payload, checks=checks, review_fields=[f["name"] for f in definition["fields"] if f["name"] in review])


def _settle(kind: FieldKind, readings: list[Reading], normalized: list[Scalar]) -> Settlement:
  if any(r["value"] is not None and normalized[i] is None for i, r in enumerate(readings)):
    return "unparsed"
  if values_agree(kind, normalized[0], normalized[1]):
    return "agreed"
  return "one_reading" if normalized[0] is None or normalized[1] is None else "disagreed"


# A model that writes "Not printed in document" where the schema says null has made no reading: the placeholder must
# never become a value a person is asked to confirm, nor a fact.
_PLACEHOLDER_SOURCE = r"(?:n/?a|none|null|unknown|okänd|okänt|saknas|ej angive[tn]|anges (?:ej|inte)|framgår (?:ej|inte)(?: av dokumentet)?|not (?:printed|stated|specified|provided|present|found|available|applicable|given|shown|listed|mentioned|included|visible)(?: (?:in|on) (?:the )?document)?|-+)\.?"  # noqa: E501
# The TS regex is `/^...$/i` without `/u`: it compares characters by their single-character upper case, and never
# folds a non-ASCII character onto an ASCII one (no U+212A KELVIN SIGN for k, no U+017F for s). Python's IGNORECASE
# folds those, so the pattern is upper-cased and matched case-sensitively against the input canonicalized the JS way.
_PLACEHOLDER = re.compile(_PLACEHOLDER_SOURCE.upper())


def _js_canonicalize(s: str) -> str:
  out = []
  for ch in s:
    up = ch.upper()
    out.append(ch if len(up) != 1 or (ord(ch) >= 128 and ord(up) < 128) else up)
  return "".join(out)


def is_placeholder(s: str) -> bool:
  return _PLACEHOLDER.fullmatch(_js_canonicalize(s)) is not None


def _read_value(v: Any) -> Scalar:
  if is_number(v):
    return v
  if not isinstance(v, str):
    return None
  s = js_trim(v)
  return v if s and not is_placeholder(s) else None


def _page(p: Any) -> int | None:
  """`typeof p === 'number' && Number.isInteger(p) && p >= 1`."""
  if not is_number(p):
    return None
  d = to_double(p)
  return int(d) if math.isfinite(d) and d == math.floor(d) and d >= 1 else None


def _to_reading(raw: Any) -> Reading:
  r: dict[str, Any] = raw if isinstance(raw, dict) else {}
  quote = r.get("quote")
  return {
    "value": _read_value(r.get("value")),
    "page": _page(r.get("page")),
    "quote": js_slice(js_trim(quote), 200) if isinstance(quote, str) and js_trim(quote) else None,
  }


def run_checks(definition: ExtractionSchemaDef, payload: Payload) -> list[CheckFailure]:
  """The checks a careful person would make on the record, whoever filled it in."""
  failures: list[CheckFailure] = []

  def value(name: str) -> Scalar:
    f = payload.get(name)
    return f.get("normalized") if f is not None else None

  for f in definition["fields"]:
    v = value(f["name"])
    if v is None:
      if f.get("required"):
        failures.append({"check": "required", "field": f["name"]})
      continue
    if f["kind"] == "orgnr" and not is_valid_org_number(js_string_of(v)):
      failures.append({"check": "orgnr_luhn", "field": f["name"]})
    if f["kind"] in ("amount", "int") and js_number_of(v) < 0:
      failures.append({"check": "non_negative", "field": f["name"]})
    if f["kind"] == "percent" and (js_number_of(v) < 0 or js_number_of(v) > 100):
      failures.append({"check": "percent_range", "field": f["name"]})
  for earlier, later in DATE_ORDER:
    start, end = value(earlier), value(later)
    if start is not None and end is not None and js_string_of(start) > js_string_of(end):
      failures.append({"check": "date_order", "field": later})
  return failures
