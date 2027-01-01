"""The open suggestions a company is shown (port of src/lib/suggestions/list.ts): at most three at a time, the highest rank first, then the
oldest. The rest stay pending, and on /pending, until one of the three is answered. Att göra and the agent briefing read these same
records."""

from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import database_error_fields
from api.common.logger import create_logger
from api.reconciliation import db

log = create_logger("suggestions")

MAX_OPEN_SUGGESTIONS: Final = 3

# Open rows read before the pending check drops answered ones.
_OPEN_ROW_SCAN: Final = 20

# The operations a suggestion can propose (src/lib/suggestions/types.ts).
SUGGESTION_OPERATION_TYPES: Final = ("enable_package", "disable_package", "create_grant")

_OPEN = """
  WITH scanned AS (
    SELECT id, suggestion_key, detector, pending_operation_id, rank, created_at FROM company_suggestions
     WHERE company_id = CAST(:company_id AS uuid) AND state = 'open' ORDER BY rank DESC, created_at LIMIT :scan
  )
  SELECT s.id AS suggestion_id, op.id AS pending_operation_id, s.detector, s.suggestion_key, op.operation_type,
         CASE WHEN jsonb_typeof(op.params -> 'package_id') = 'string' THEN op.params ->> 'package_id' END AS package_id, op.title,
         CASE WHEN jsonb_typeof(op.preview_data -> 'reason') = 'string' THEN op.preview_data ->> 'reason' END AS reason, s.created_at
    FROM scanned s
    JOIN pending_operations op ON op.id = s.pending_operation_id
   WHERE op.company_id = CAST(:company_id AS uuid) AND op.status = 'pending' AND op.operation_type = ANY(:operation_types)
   ORDER BY s.rank DESC, s.created_at LIMIT :limit
"""


async def list_open_suggestions(session: AsyncSession, company_id: UUID | str, *, limit: int = MAX_OPEN_SUGGESTIONS) -> list[dict[str, Any]]:
  """listOpenSuggestions: OpenSuggestion rows, each with its still pending operation. A failed read is no suggestions, never a broken
  page or briefing."""
  params = {"company_id": str(company_id), "scan": _OPEN_ROW_SCAN, "operation_types": list(SUGGESTION_OPERATION_TYPES), "limit": limit}
  found, error = await db.attempt(session, lambda: db.rows(session, _OPEN, params))
  if error is not None:
    fields = database_error_fields(error)
    log.warn("open suggestions could not be read", {"companyId": str(company_id), "error": fields["message"] if fields else str(error)})
  return found or []
