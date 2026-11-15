"""Audit trail query (AuditTrailQuerySchema of lib/api/schemas.ts, ported early for GET /audit-trail)."""

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from api.common.js_json import js_to_number

# The AuditAction values the audit trail filters on (schemas.ts auditActions; RESET_SNAPSHOT and GUARD_BYPASSED
# are AuditAction members the filter does not offer).
type AuditTrailAction = Literal[
  "INSERT",
  "UPDATE",
  "DELETE",
  "COMMIT",
  "REVERSE",
  "CORRECT",
  "LOCK_PERIOD",
  "CLOSE_PERIOD",
  "DOCUMENT_DELETE_BLOCKED",
  "RETENTION_BLOCK",
  "SECURITY_EVENT",
  "INTEGRITY_FAILURE",
  "COMMITTED_AT_OVERRIDE",
]


def _coerce_number(value: Any) -> Any:
  """z.coerce.number(): Number(value), so '2' and '2.0' are 2 and 'abc' is NaN (refused by the int check)."""
  if isinstance(value, str):
    number = js_to_number(value)
    return int(number) if math.isfinite(number) and number.is_integer() else number
  return value


type CoercedInt = Annotated[int, BeforeValidator(_coerce_number), Field(strict=True)]
# isoDateSchema: shape only (lib/invariants ISO_DATE_RE), message 'Expected YYYY-MM-DD'. [0-9], not \d: the JS
# regex has no u flag, so only ASCII digits match, while pydantic-core's \d matches any Unicode digit.
type IsoDate = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]


class AuditTrailQuery(BaseModel):
  model_config = ConfigDict(extra="ignore")

  action: AuditTrailAction | None = None
  table_name: Annotated[str, Field(min_length=1)] | None = None
  record_id: Annotated[str, Field(min_length=1)] | None = None
  from_date: IsoDate | None = None
  to_date: IsoDate | None = None
  page: Annotated[CoercedInt, Field(ge=1)] = 1
  page_size: Annotated[CoercedInt, Field(ge=1, le=200)] = 50
