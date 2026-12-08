"""Handles in request fields, port of src/lib/handles/fields.ts: which field holds which type of id, and the
normalisation the v1 wrapper and the MCP dispatcher run on a body or a query value.

A field's type comes from its name: `<base>_id` / `<base>_ids`, alone or after a qualifier (`credited_invoice_id`),
for each registry field base, the longest base first. A handle of the field's type becomes its UUID; a handle of
another type is a mismatch; a plain UUID, a handle-shaped string of an unknown prefix and anything else is left to the
field validation it always had. Foreign ids (`external_*`, `provider_*`) and the ids of rows no handle names are never
typed.
"""

import re
from collections.abc import Mapping
from typing import Any, Literal, TypedDict, cast

from api.common.handles.format import ParsedHandle, parse_handle
from api.common.handles.registry import HANDLE_RESOURCES, HandleType, handle_resource
from api.common.zod import js_trim

_FOREIGN_FIELD_PREFIXES = ("external_", "provider_")

# Names that end in a typed base but hold the id of a row no handle names.
_NON_ID_FIELDS = frozenset({"salary_run_employee_id", "salary_run_employee_ids", "skattekonto_transaction_id", "skattekonto_transaction_ids"})

# Names whose base is not a registry field base.
_EXACT_FIELD_TYPES: dict[str, HandleType] = {"value_id": "dimension_value"}

_FIELD_BASES: list[tuple[str, HandleType]] = sorted(
  ((base, cast(HandleType, r.type)) for r in HANDLE_RESOURCES for base in r.fields), key=lambda pair: len(pair[0]), reverse=True
)

type FieldTypeOverrides = Mapping[str, HandleType | None]


def type_for_field(key: str, overrides: FieldTypeOverrides | None = None) -> HandleType | None:
  """The type a field holds, or None for a field that holds no typed id. A surface override wins (None: untyped)."""
  if overrides is not None and key in overrides:
    return overrides[key]
  if key in _EXACT_FIELD_TYPES:
    return _EXACT_FIELD_TYPES[key]
  if key in _NON_ID_FIELDS:
    return None
  if any(key.startswith(p) for p in _FOREIGN_FIELD_PREFIXES):
    return None
  for base, type_ in _FIELD_BASES:
    for suffix in (f"{base}_id", f"{base}_ids"):
      if key == suffix or key.endswith(f"_{suffix}"):
        return type_
  return None


class HandleMismatch(TypedDict):
  field: str
  expected_type: HandleType | None
  expected_prefix: str | None
  received_type: HandleType
  received_prefix: str
  message: str


def _with_article(label: str) -> str:
  return f"{'an' if re.match(r'[aeiou]', label) else 'a'} {label}"


def mismatch_for(field: str, expected: HandleType | None, received: ParsedHandle) -> HandleMismatch:
  want = handle_resource(expected) if expected is not None else None
  got = handle_resource(received["type"])
  message = (
    f"{field} takes {_with_article(want.label)} id (a {want.prefix}_ handle or a plain UUID); the {got.prefix}_ handle sent names {_with_article(got.label)}."
    if want is not None
    else f"{field} takes a plain UUID; the {got.prefix}_ handle sent names {_with_article(got.label)}."
  )
  return {
    "field": field,
    "expected_type": expected,
    "expected_prefix": want.prefix if want is not None else None,
    "received_type": received["type"],
    "received_prefix": received["prefix"],
    "message": message,
  }


class Resolved(TypedDict):
  value: Any
  changed: bool


class Mismatched(TypedDict):
  mismatch: HandleMismatch


def resolve_id_value(value: Any, expected: HandleType | None, field: str) -> Resolved | Mismatched:
  """One id value: a handle of the expected type becomes its UUID, one of another type is a mismatch, anything else
  passes unchanged."""
  parsed = parse_handle(value)
  if parsed is None:
    return {"value": value, "changed": False}
  if parsed["type"] != expected:
    return {"mismatch": mismatch_for(field, expected, parsed)}
  return {"value": parsed["uuid"], "changed": True}


class NormalizeOk[T](TypedDict):
  ok: Literal[True]
  value: T
  changed: bool


class NormalizeFailed(TypedDict):
  ok: Literal[False]
  mismatches: list[HandleMismatch]


type NormalizeResult[T] = NormalizeOk[T] | NormalizeFailed


def normalize_handle_fields[T](input_: T, overrides: FieldTypeOverrides | None = None) -> NormalizeResult[T]:
  """A request body with every typed handle field replaced by its UUID, at any depth (dotted paths name a field at
  fault). Unchanged input comes back as the very same object; the input is never mutated."""
  mismatches: list[HandleMismatch] = []

  def visit(node: Any, path: str) -> tuple[Any, bool]:
    if isinstance(node, list):
      changed = False
      items: list[Any] = []
      for i, item in enumerate(node):
        value, item_changed = visit(item, f"{path}.{i}" if path else str(i))
        changed = changed or item_changed
        items.append(value)
      return (items, True) if changed else (node, False)
    if not isinstance(node, dict):
      return node, False
    changed = False
    out: dict[str, Any] = {}
    for key, raw in node.items():
      field = f"{path}.{key}" if path else key
      type_ = type_for_field(key, overrides)
      if type_ is not None and isinstance(raw, str | list):
        value, field_changed = _resolve_id_field(raw, type_, field, mismatches)
        out[key] = value
        changed = changed or field_changed
        continue
      value, child_changed = visit(raw, field)
      out[key] = value
      changed = changed or child_changed
    return (out, True) if changed else (node, False)

  value, changed = visit(input_, "")
  if mismatches:
    return {"ok": False, "mismatches": mismatches}
  return {"ok": True, "value": value, "changed": changed}


def _resolve_id_field(raw: str | list[Any], type_: HandleType, field: str, mismatches: list[HandleMismatch]) -> tuple[Any, bool]:
  if isinstance(raw, str):
    r = resolve_id_value(raw, type_, field)
    if "mismatch" in r:
      mismatches.append(cast(Mismatched, r)["mismatch"])
      return raw, False
    resolved = cast(Resolved, r)
    return resolved["value"], resolved["changed"]
  changed = False
  out: list[Any] = []
  for i, item in enumerate(raw):
    r = resolve_id_value(item, type_, f"{field}.{i}")
    if "mismatch" in r:
      mismatches.append(cast(Mismatched, r)["mismatch"])
      out.append(item)
      continue
    resolved = cast(Resolved, r)
    changed = changed or resolved["changed"]
    out.append(resolved["value"])
  return (out, True) if changed else (raw, False)


class QueryValueOk(TypedDict):
  value: str
  changed: bool


class QueryValueFailed(TypedDict):
  mismatches: list[HandleMismatch]


def normalize_query_value(key: str, value: str, overrides: FieldTypeOverrides | None = None) -> QueryValueOk | QueryValueFailed:
  """A query parameter's value with its handles replaced: one id, or a comma list on a `*_ids` key."""
  type_ = type_for_field(key, overrides)
  if type_ is None:
    return {"value": value, "changed": False}
  parts = value.split(",") if key.endswith("_ids") else [value]
  mismatches: list[HandleMismatch] = []
  changed = False
  out: list[str] = []
  for part in parts:
    r = resolve_id_value(js_trim(part), type_, key)
    if "mismatch" in r:
      mismatches.append(cast(Mismatched, r)["mismatch"])
      out.append(part)
      continue
    resolved = cast(Resolved, r)
    if not resolved["changed"]:
      out.append(part)
      continue
    changed = True
    out.append(cast(str, resolved["value"]))
  if mismatches:
    return {"mismatches": mismatches}
  return {"value": ",".join(out), "changed": True} if changed else {"value": value, "changed": False}
