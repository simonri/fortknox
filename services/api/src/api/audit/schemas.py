"""Audit trail query (AuditTrailQuerySchema of lib/api/schemas.ts, ported early by platform.api.01). Its route, GET
/audit-trail, was deleted upstream at f55bc8614; the schema stays for its other readers."""

from typing import Annotated, Literal

from api.common.zod import OMIT, ZCoerceInt, ZodModel, ZString, gte, lte, min_len, regex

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


class AuditTrailQuery(ZodModel):
  # .optional() keys: absent stays absent, an explicit null is refused (as Zod refuses it).
  action: AuditTrailAction = OMIT
  table_name: Annotated[ZString, min_len(1)] = OMIT
  record_id: Annotated[ZString, min_len(1)] = OMIT
  from_date: IsoDate = OMIT
  to_date: IsoDate = OMIT
  # z.coerce.number().int().min(1): Number(raw), then the NaN/Infinity, int and bound checks in Zod's order.
  page: Annotated[ZCoerceInt, gte(1)] = 1
  page_size: Annotated[ZCoerceInt, gte(1), lte(200)] = 50
