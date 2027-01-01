"""What a decision row records about the inputs it was made on (port of src/lib/suggestion-log/provenance.ts; bankLineInputHash and
inboxInputHash come with agent.api.26).

input_hash is the SHA-256 (lowercase hex) of the canonical JSON of the inputs: RFC 8785 (JCS), object keys sorted by UTF-16 code unit, no
whitespace, numbers in their shortest JSON form. Anyone can recompute it from the row and the records it names. For an approved staged
operation (schema 'pending_operation.v1') those are its type, its params and the preview the approver was shown, and the row is immutable
once committed.
"""

import hashlib
from collections.abc import Mapping
from typing import Any

from api.common.js_error import UNDEFINED
from api.common.js_json import js_stringify, to_js_value


def canonical_json(value: Any) -> str:
  """canonicalJson, of a JavaScript value (api.common.js_json.to_js_value)."""
  if value is None or value is UNDEFINED:
    return "null"
  if isinstance(value, list):
    return f"[{','.join(canonical_json(item) for item in value)}]"
  if isinstance(value, Mapping):
    keys = sorted((key for key in value if value[key] is not UNDEFINED), key=lambda key: key.encode("utf-16-be", "surrogatepass"))
    return f"{{{','.join(f'{js_stringify(key)}:{canonical_json(value[key])}' for key in keys)}}}"
  return js_stringify(value) or "null"


def sha256_hex(text: str) -> str:
  return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def operation_input_hash(*, operation_type: str, params: Any, preview: Any) -> str:
  """operationInputHash: the approved preview and the params the commit ran, as one staged operation's decision inputs."""
  return sha256_hex(canonical_json(to_js_value({"schema": "pending_operation.v1", "operation_type": operation_type, "params": params, "preview": preview})))
