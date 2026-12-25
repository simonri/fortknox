"""Taking a deadline off the company's list (port of src/lib/deadlines/removal.ts, ported early by tax.api.01). One rule
for every door: the dashboard (DELETE /deadlines/{id}) and the operation deadlines.delete, which gnubok_delete_deadline
is generated from.

The rule:
  - the deadline is the company's and still on its list. A dismissed system deadline is hidden everywhere
    (deadlines/open), so it is not found here either;
  - a deadline added by hand (source 'user') is deleted;
  - a deadline generated from the tax settings (source 'system') is dismissed, never deleted: the nightly repair
    recreates a missing upcoming system row within a day, while a dismissed one satisfies the generator and the repair the
    way a completed one does, so the removal holds. The row stays in the table, hidden from every surface;
  - open or ticked off alike. A deadline is a reminder: no verifikat, period or filing is touched, and a recorded moms or
    AGI filing stays on record without it;
  - a row that vanishes between the read and the write (a regeneration replacing the set) is not found, never a success
    that persisted nothing.

A dry run reads and says what would happen; it writes nothing (it is also the MCP staging preview).
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, failure
from api.deadlines.completion import deadline_not_found, deadline_preview_head, find_listed_deadline
from api.invoices.service import OperationOutcome

_WHERE = "WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)"


async def remove_deadline(session: AsyncSession, company_id: UUID | str, deadline_id: str, *, dry_run: bool) -> OperationOutcome:
  """`data`: {deadline_id, title, source, effect}, `effect` 'deleted' for a deadline added by hand and 'dismissed' for a
  generated one."""
  found = await find_listed_deadline(session, company_id, deadline_id)
  if not found.ok:
    return found
  existing = found.data
  effect = "dismissed" if existing["source"] == "system" else "deleted"

  if dry_run:
    preview = {**deadline_preview_head(existing), "source": existing["source"], "is_completed": bool(existing["is_completed"]), "effect": effect}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  statement = (
    f"UPDATE deadlines SET dismissed_at = now() {_WHERE} AND source = 'system' AND dismissed_at IS NULL RETURNING id"
    if effect == "dismissed"
    # Never a generated row: it is dismissed above, so the repair cannot bring it back.
    else f"DELETE FROM deadlines {_WHERE} AND source <> 'system' RETURNING id"
  )
  removed = await attempt(session, statement, {"id": existing["id"], "c": str(company_id)})
  if removed.error is not None:
    return failure("UNKNOWN_ERROR", error=removed.error)
  if not removed.rows:
    return deadline_not_found(deadline_id)
  return OperationOutcome(ok=True, data={"deadline_id": existing["id"], "title": existing["title"], "source": existing["source"], "effect": effect})
