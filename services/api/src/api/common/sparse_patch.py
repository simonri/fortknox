"""Sparse PATCH parsing: keep only the fields the caller actually sent (port of lib/api/sparse-patch.ts, ported
early by platform.api.01).

A `.partial()` schema still fills its defaults, so a route that writes the parsed object would reset every
defaulted column on every PATCH. The output here holds exactly the keys that are both literally present in the raw
JSON body and known to the schema:

- `{"amount": 5500}` gives `amount` only; defaults never materialise.
- `{"note": null}` keeps `note: None`: an explicit null is a deliberate clear.
- an absent key stays absent; an unknown key is dropped (mass-assignment defense).
- an array value is taken wholesale, empty included; a nested object is replaced wholesale, inner defaults included
  (shallow by design: the sink is `SET col = $1`).
- a body that is not a JSON object is rejected.

Validation is unchanged: the schema parses the whole raw body first, so model validators still see the
default-filled object. Only the write set is narrowed.
"""

from typing import Any

from api.common.zod import SafeParseResult, ZodIssue, ZodValidationError, parse, zod_output

# Own properties JSON.parse can produce that must never be carried into an object.
POLLUTING_KEYS = frozenset({"__proto__", "constructor", "prototype"})


def is_patch_document(raw: Any) -> bool:
  """A patch document is a plain JSON object: not null, not an array, not a scalar."""
  return isinstance(raw, dict)


def sparse_patch(schema: Any, raw_body: Any) -> SafeParseResult[dict[str, Any]]:
  """Parse `raw_body` with `schema`, then keep only the keys the caller literally sent."""
  if not is_patch_document(raw_body):
    return SafeParseResult(success=False, error=ZodValidationError([ZodIssue("invalid_type", [], "Body must be a JSON object.")]))
  try:
    parsed = zod_output(parse(schema, raw_body))
  except ZodValidationError as e:
    return SafeParseResult(success=False, error=e)
  # A schema whose output is not an object has no keys to narrow: the caller misused the helper.
  if not isinstance(parsed, dict):
    raise TypeError("sparsePatch requires a schema whose output is an object; got " + ("object" if parsed is None else type(parsed).__name__))
  present = {key for key in raw_body if key not in POLLUTING_KEYS}
  # Iterate the PARSED output, not the raw body: unknown keys the schema stripped must not reappear, and the values
  # are the validated ones.
  return SafeParseResult(success=True, data={key: value for key, value in parsed.items() if key in present})


class SparsePatchBody:
  """sparsePatchBody(schema): a schema for validate_body/validate_json that yields the sparse patch. Issues are
  forwarded with their own code and path, so the 400 envelope is the one plain `validate_body(schema)` gives."""

  def __init__(self, schema: Any) -> None:
    self.schema = schema

  def zod_parse(self, raw: Any) -> dict[str, Any]:
    result = sparse_patch(self.schema, raw)
    if result.error is not None:
      raise result.error
    return result.data or {}


def sparse_patch_body(schema: Any) -> SparsePatchBody:
  return SparsePatchBody(schema)
