"""Pinned previews (port of src/lib/operations/preview-token.ts): a dry run answers, beside its preview, a
`preview_token` that fingerprints what the preview was computed from, and a commit that sends the token back is refused
(PREVIEW_STALE, nothing written) when the same dry run, recomputed at commit time, no longer fingerprints the same.

The token is `pv1.` + base64url(SHA-256(canonical JSON of { v: 1, operation, company_id, input, preview })). A
fingerprint, not an authorization, and not a lock: the commit's own checks and the DB triggers stay the authority.
"""

import base64
import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from uuid import UUID

from api.common.js_json import js_stringify, to_js_value
from api.operations.types import Operation, OperationOutcome

# The request header a v1 commit carries the token in.
PREVIEW_TOKEN_HEADER: Final = "Preview-Token"

# The sentence a malformed token is refused with (VALIDATION_ERROR), on every door.
MALFORMED_PREVIEW_TOKEN_MESSAGE: Final = (
  "Not a preview token: send back the preview_token a dry run of this same request answered (pv1. followed by 43 characters)."
)

_PREFIX = "pv1."
# SHA-256 is 32 bytes: 43 base64url characters, no padding.
_TOKEN_SHAPE = re.compile(r"pv1\.[A-Za-z0-9_-]{43}")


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


def operation_preview_token(op: Operation, company_id: UUID | str, input_: Any, preview: Mapping[str, Any]) -> str:
  """operationPreviewToken: the token of the operation's dry run for the validated `input_`. Every door computes it here, so they cannot
  disagree."""
  return compute_preview_token(operation_id=op.id, company_id=company_id, input_=input_, preview=preview, volatile_keys=op.volatile_preview_keys)


def is_preview_token(value: str) -> bool:
  """Whether `value` has the shape of a token this version issues."""
  return _TOKEN_SHAPE.fullmatch(value) is not None


def preview_stale_failure(preview: Mapping[str, Any], preview_token: str) -> OperationOutcome:
  """previewStaleFailure: PREVIEW_STALE with the fresh preview and its token, so the caller can show what the commit would do now and commit
  that instead."""
  return OperationOutcome(ok=False, code="PREVIEW_STALE", details={"preview": preview, "preview_token": preview_token})
