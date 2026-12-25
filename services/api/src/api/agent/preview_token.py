"""Pinned previews (src/lib/operations/preview-token.ts, agent.api.22): a dry run answers, beside its preview, a
`preview_token` that fingerprints what the preview was computed from, and a commit that sends the token back is refused
(PREVIEW_STALE, nothing written) when the same dry run, recomputed at commit time, no longer fingerprints the same.

Ported ahead by salary.api.11 (stubs/salary.csv): only the fingerprint the semesterlöneskuld routes compute. Agent brings
the header, the malformed-token sentence and previewStaleFailure with lib/operations.

The token is `pv1.` + base64url(SHA-256(canonical JSON of { v: 1, operation, company_id, input, preview })). A
fingerprint, not an authorization, and not a lock: the commit's own checks and the DB triggers stay the authority.
"""

import base64
import hashlib
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from api.common.js_json import js_stringify, to_js_value

_PREFIX = "pv1."


def canonical_json(value: Any) -> str:
  """The value as the wire carries it (JSON semantics), object keys sorted as JavaScript sorts them (UTF-16 code units),
  no insignificant whitespace, numbers as JSON.stringify renders them (so 50 stays 50, never 50.0)."""
  return _canonical(to_js_value(value))


def _canonical(value: Any) -> str:
  if isinstance(value, Mapping):
    keys = sorted(value, key=lambda key: str(key).encode("utf-16-be", "surrogatepass"))
    return "{" + ",".join(f"{js_stringify(str(key))}:{_canonical(value[key])}" for key in keys) + "}"
  if isinstance(value, list | tuple):
    return "[" + ",".join(_canonical(item) for item in value) + "]"
  return js_stringify(value)


def compute_preview_token(*, operation_id: str, company_id: UUID | str, input_: Any, preview: Mapping[str, Any], volatile_keys: Sequence[str] = ()) -> str:
  """The preview token for one dry run. `input_`: the operation's validated input. `volatile_keys`: the operation's
  volatilePreviewKeys, top-level preview keys left out."""
  pinned = {key: value for key, value in preview.items() if key not in volatile_keys}
  fingerprinted = {"v": 1, "operation": operation_id, "company_id": str(company_id).lower(), "input": input_, "preview": pinned}
  digest = hashlib.sha256(canonical_json(fingerprinted).encode("utf-8", "surrogatepass")).digest()
  return _PREFIX + base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
