"""Recording a skattekontoutdrag's rows (recordSkattekontoFileImport of src/lib/import/skattekonto-file/import-file.ts, and
import-service.ts; the door that receives the file itself, importSkattekontoFile, is import_export.api.12's).

It books nothing: the rows land in skattekonto_transactions (source file_import) and are booked later through the
skattekonto rules, exactly as rows from Skatteverket's API are."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import OperationOutcome, attempt, db_message, failure, sqlstate
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.error_messages import get_error_message
from api.parties.rows import insert_many_returning, json_rows
from api.skatteverket import service as skatteverket

_BATCH_SIZE: Final = 200
_UNIQUE_VIOLATION: Final = "23505"


@dataclass(slots=True)
class SkattekontoFileImportOutcome:
  imported: int = 0
  duplicates: int = 0
  promoted: int = 0
  errors: int = 0
  first_error: str | None = None

  def fail(self, rows: int, error: BaseException) -> None:
    self.errors += rows
    self.first_error = self.first_error or db_message(error)


async def fetch_existing_skattekonto_rows(session: AsyncSession, company_id: UUID, date_from: str, date_to: str) -> list[dict[str, Any]]:
  """The rows already stored in the statement's date span."""
  found = await attempt(
    session,
    "SELECT id, dedup_key, status, transaktionsdatum, transaktionstext, belopp_skatteverket FROM skattekonto_transactions "
    + "WHERE company_id = :c AND transaktionsdatum BETWEEN :f AND :t ORDER BY id",
    {"c": company_id, "f": date.fromisoformat(date_from), "t": date.fromisoformat(date_to)},
  )
  if found.error is not None:
    raise found.error
  return json_rows(found)


async def execute_skattekonto_file_import(
  session: AsyncSession, company_id: UUID, file_import_id: UUID, rows: Sequence[Mapping[str, Any]]
) -> SkattekontoFileImportOutcome:
  """Insert the new rows, mark as booked the upcoming ones the statement proves settled, and skip those already booked.
  The split is made here against the table, never the client's. A batch that meets a unique key (a sync at the same time)
  goes in row by row, so one conflict counts as a duplicate instead of failing the import."""
  dates = sorted(row["transaktionsdatum"] for row in rows)
  existing = await fetch_existing_skattekonto_rows(session, company_id, dates[0], dates[-1])
  partition = skatteverket.partition_file_rows(skatteverket.assign_file_dedup_keys(rows), existing)
  outcome = SkattekontoFileImportOutcome(duplicates=len(partition["duplicates"]))

  new_rows = [
    {
      "company_id": company_id,
      "dedup_key": entry["dedup_key"],
      "transaktionsdatum": date.fromisoformat(entry["row"]["transaktionsdatum"]),
      "transaktionstext": entry["row"]["transaktionstext"],
      "belopp_skatteverket": entry["row"]["belopp"],
      "status": "booked",
      "source": "file_import",
      "file_import_id": file_import_id,
    }
    for entry in partition["to_insert"]
  ]
  for start in range(0, len(new_rows), _BATCH_SIZE):
    batch = new_rows[start : start + _BATCH_SIZE]
    written = await insert_many_returning(session, "skattekonto_transactions", batch)
    if written.error is None:
      outcome.imported += len(batch)
      continue
    if sqlstate(written.error) != _UNIQUE_VIOLATION:
      outcome.fail(len(batch), written.error)
      continue
    for row in batch:
      one = await insert_many_returning(session, "skattekonto_transactions", [row])
      if one.error is None:
        outcome.imported += 1
      elif sqlstate(one.error) == _UNIQUE_VIOLATION:
        outcome.duplicates += 1
      else:
        outcome.fail(1, one.error)

  for promotion in partition["promotions"]:
    updated = await attempt(
      session,
      "UPDATE skattekonto_transactions SET status = 'booked' "
      + "WHERE id = CAST(CAST(:i AS text) AS uuid) AND company_id = :c AND status = 'upcoming' RETURNING id",
      {"i": promotion["existing_id"], "c": company_id},
    )
    if updated.error is not None:
      outcome.fail(1, updated.error)
    elif updated.rows:  # none when a sync at the same time already booked it
      outcome.promoted += 1
  return outcome


async def _create_record(ctx: OperationContext, values: dict[str, Any]) -> Any:
  columns = list(values)
  updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in columns if column not in ("company_id", "file_hash"))
  return await attempt(
    ctx.session,
    f"INSERT INTO skattekonto_file_imports ({', '.join(columns)}) VALUES ({', '.join(f':{c}' for c in columns)}) "
    + f"ON CONFLICT (company_id, file_hash) DO UPDATE SET {updates} RETURNING id",
    values,
  )


async def record_skattekonto_file_import(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome:
  """Record the import (one per company and file hash) and write its rows. `input_`: rows ({transaktionsdatum,
  transaktionstext, belopp}), filename, file_hash, variant ('csv' or 'skv') and closing_saldo."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  rows, closing_saldo = input_["rows"], input_.get("closing_saldo")
  dates = sorted(row["transaktionsdatum"] for row in rows)
  try:
    created = await _create_record(
      ctx,
      {
        "company_id": company_id,
        "user_id": ctx.user_id,
        "filename": input_["filename"],
        "file_hash": input_["file_hash"],
        "file_variant": input_["variant"],
        "row_count": len(rows),
        "date_from": date.fromisoformat(dates[0]),
        "date_to": date.fromisoformat(dates[-1]),
        "closing_saldo": closing_saldo,
        "status": "processing",
      },
    )
    if created.error is not None or created.first is None:
      log.error("failed to create skattekonto_file_imports record", error=str(created.error or "no record returned"))
      reason = get_error_message(created.error) if created.error is not None else "unknown"
      return failure("SKATTEKONTO_FILE_IMPORT_RECORD_FAILED", details={"reason": reason})
    import_id = created.first["id"]

    outcome = await execute_skattekonto_file_import(session, company_id, import_id, rows)
    if outcome.errors:
      log.error("skattekonto file import reported row errors", error=outcome.first_error, errorCount=outcome.errors)

    finished = await attempt(
      session,
      "UPDATE skattekonto_file_imports SET imported_count = :imported, duplicate_count = :duplicates, promoted_count = :promoted, "
      + "status = :status, error_message = :message WHERE id = :id",
      {
        "imported": outcome.imported,
        "duplicates": outcome.duplicates,
        "promoted": outcome.promoted,
        "status": "failed" if outcome.errors and not outcome.imported else "completed",
        "message": f"{outcome.errors} rader kunde inte importeras: {outcome.first_error or ''}" if outcome.errors else None,
        "id": import_id,
      },
    )
    if finished.error is not None:
      # The rows are written; only the record would still say "processing".
      log.error("failed to finalize skattekonto_file_imports record", error=str(finished.error))

    # The first rows: derive the skattekonto account from the books while the company has not chosen one (PH 175).
    if outcome.imported:
      await skatteverket.ensure_skattekonto_account_derived(session, company_id, lambda error: log.warning("skattekonto account not derived", error=str(error)))
  except Exception as error:
    log.exception("skattekonto file execute failed")
    return failure("SKATTEKONTO_FILE_EXECUTE_FAILED", details={"reason": get_error_message(error)})
  return OperationOutcome(
    ok=True,
    created=True,
    data={
      "import_id": str(import_id),
      "imported": outcome.imported,
      "duplicates": outcome.duplicates,
      "promoted": outcome.promoted,
      "errors": outcome.errors,
      "date_from": dates[0],
      "date_to": dates[-1],
      "closing_saldo": closing_saldo,
    },
  )
