"""Register import runs (port of src/lib/import/register-runs.ts, the recording half): what a customer, supplier or article
import did, so it can be undone. The execute routes record one run after the import: the ids it created and, for each
existing row it changed, the fields before and after. The undo is ported by import_export.api.08.
"""

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.logging import Logger
from api.parties.rows import json_rows

type RegisterKind = Literal["customers", "suppliers", "articles"]
type Row = dict[str, Any]


class RegisterUpdatedRow(TypedDict):
  """One updated row: the fields the import changed, before and after."""

  id: str
  before: Row
  after: Row


# Never restored: identity, ownership and timestamps, and the party link, which follows the restored org number. The undo
# skips the same columns.
_NOT_RESTORED = frozenset({"id", "company_id", "user_id", "created_at", "updated_at", "party_id"})


async def snapshot_rows_for_undo(
  session: AsyncSession, company_id: UUID, kind: RegisterKind, ids: Sequence[str] | None = None, *, update_duplicates: bool
) -> dict[str, Row]:
  """snapshotRowsForUndo: the full rows an import may overwrite, read before it writes: those in `ids`, or the whole
  register. Nothing when duplicates are skipped, since the import then only creates."""
  if not update_duplicates or (ids is not None and not ids):
    return {}
  chosen = " AND id = ANY(CAST(:ids AS uuid[]))" if ids is not None else ""
  params: dict[str, Any] = {"company_id": company_id} | ({"ids": list(ids)} if ids is not None else {})
  found = await attempt(session, f"SELECT * FROM {kind} WHERE company_id = :company_id{chosen} ORDER BY id", params)
  if found.error is not None:
    raise found.error
  return {row["id"]: row for row in json_rows(found)}


def diff_updated_rows(before: Mapping[str, Row], created_ids: Collection[str], updated: Iterable[Row]) -> list[RegisterUpdatedRow]:
  """diffUpdatedRows: the fields each updated row changed. A row matched twice in one file counts once (first snapshot,
  last result); a row this run created is left out (the undo deletes it), and so is one whose update changed nothing."""
  last = {row["id"]: row for row in updated}
  out: list[RegisterUpdatedRow] = []
  for row_id, after in last.items():
    previous = before.get(row_id)
    if previous is None or row_id in created_ids:
      continue
    changed = [key for key in after if key not in _NOT_RESTORED and key in previous and previous[key] != after[key]]
    if changed:
      out.append({"id": row_id, "before": {key: previous[key] for key in changed}, "after": {key: after[key] for key in changed}})
  return out


async def record_register_import_run(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  kind: RegisterKind,
  *,
  created: Sequence[Row],
  updated: Sequence[Row],
  before: Mapping[str, Row],
  log: Logger,
) -> str | None:
  """recordRegisterImportRun: the run's id, or None when there was nothing to record or the insert failed. Never raises
  for that: the import has happened and is reported as such, and only this run's undo is lost."""
  created_ids = [row["id"] for row in created]
  updated_rows = diff_updated_rows(before, set(created_ids), updated)
  if not created_ids and not updated_rows:
    return None
  recorded = await attempt(
    session,
    "INSERT INTO register_import_runs (company_id, user_id, kind, created_ids, updated_rows) "
    + "VALUES (:company_id, :user_id, :kind, CAST(:created_ids AS uuid[]), CAST(:updated_rows AS jsonb)) RETURNING id",
    {"company_id": company_id, "user_id": user_id, "kind": kind, "created_ids": created_ids, "updated_rows": json.dumps(updated_rows)},
  )
  if recorded.error is not None:
    log.error(
      "register import run not recorded: this import cannot be undone",
      error=str(recorded.error),
      kind=kind,
      created=len(created_ids),
      updated=len(updated_rows),
    )
    return None
  return str(recorded.rows[0]["id"])
