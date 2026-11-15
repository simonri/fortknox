"""Audit trail query (AuditTrailQuerySchema of lib/api/schemas.ts, ported early for GET /audit-trail)."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict

from api.common.zod import ZCoerceInt, ZString, gte, lte, min_len, regex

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


# isoDateSchema (lib/invariants/zod.ts): ISO_DATE_RE with ISO_DATE_MESSAGE. The JS source runs through js_regex,
# so \d is ASCII as in a JS regex without the u flag.
type IsoDate = Annotated[ZString, regex(r"^\d{4}-\d{2}-\d{2}$", "Expected YYYY-MM-DD")]


class AuditTrailQuery(BaseModel):
  model_config = ConfigDict(extra="ignore")

  action: AuditTrailAction | None = None
  table_name: Annotated[ZString, min_len(1)] | None = None
  record_id: Annotated[ZString, min_len(1)] | None = None
  from_date: IsoDate | None = None
  to_date: IsoDate | None = None
  # z.coerce.number().int().min(1): Number(raw), then the NaN/Infinity, int and bound checks in Zod's order.
  page: Annotated[ZCoerceInt, gte(1)] = 1
  page_size: Annotated[ZCoerceInt, gte(1), lte(200)] = 50
