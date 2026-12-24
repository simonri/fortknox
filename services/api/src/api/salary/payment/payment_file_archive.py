"""The archived salary payment files of a run (port of src/lib/salary/payment/payment-file-archive.ts): every file the
payment-file builder (build_payment_file.py) handed out, as the immutable salary_payment_files row it wrote first
(BFL 7 kap. 1 §, seven-year retention). A regeneration adds a row and never rewrites one, so the list is the record
of what went to the bank.

Shared by the v1 list route (GET /salary-runs/{id}/payment-files) and the MCP operation
(lib/operations/salary-payment-files.ts). Newest first, keyset paginated on (generated_at, id) with the default v1
cursor. Outcomes are the TS objects as dicts: `{ok: True, files, nextCursor}`, `{ok: False, code: 'RUN_NOT_FOUND'}`
or `{ok: False, code: 'DB_ERROR', cause}` with the raw database error (its SQLSTATE decides the answer).
"""

from typing import Any

from api.public_v1 import service as public_v1
from api.salary.rows import attempt, json_rows, select_rows
from sqlalchemy.ext.asyncio import AsyncSession

# Explicit projection: never SELECT *.
ARCHIVE_COLUMNS = (
  "id, format, filename, content_type, charset, sha256, byte_size, payment_date, "
  + "employee_count, total_amount, generated_at, version, previous_not_approved_confirmed, content"
)


async def list_salary_payment_files(session: AsyncSession, *, company_id: Any, salary_run_id: str, limit: int, cursor: str | None = None) -> dict[str, Any]:
  # The run itself first, so an empty list unambiguously means "run exists, no file generated yet".
  run = await select_rows(session, "salary_runs", {"company_id": company_id, "id": salary_run_id}, columns="id")
  if run.error is not None:
    return {"ok": False, "code": "DB_ERROR", "cause": run.error}
  if not run.rows:
    return {"ok": False, "code": "RUN_NOT_FOUND"}

  # The default cursor carries (created_at, id); here the timestamp is generated_at, the archive row's only clock.
  decoded = public_v1.decode_default_cursor(cursor)

  where = "company_id = :c AND salary_run_id = CAST(CAST(:r AS text) AS uuid)"
  params: dict[str, Any] = {"c": company_id, "r": salary_run_id, "n": limit + 1}
  if decoded is not None:
    # `.or(generated_at.lt.<ts>,and(generated_at.eq.<ts>,id.lt.<id>))`: strictly before the cursor row.
    ts = "CAST(CAST(:cursor_ts AS text) AS timestamptz)"
    where += f" AND (generated_at < {ts} OR (generated_at = {ts} AND id < CAST(CAST(:cursor_id AS text) AS uuid)))"
    params["cursor_ts"] = decoded["ts"]
    params["cursor_id"] = decoded["id"]

  result = await attempt(session, f"SELECT {ARCHIVE_COLUMNS} FROM salary_payment_files WHERE {where} ORDER BY generated_at DESC, id DESC LIMIT :n", params)
  if result.error is not None:
    return {"ok": False, "code": "DB_ERROR", "cause": result.error}

  rows = json_rows(result)
  trimmed = rows[:limit]
  last = trimmed[-1] if trimmed else None
  next_cursor = public_v1.encode_default_cursor({"id": last["id"], "created_at": last["generated_at"]}) if len(rows) > limit and last is not None else None

  return {
    "ok": True,
    "nextCursor": next_cursor,
    "files": [
      {
        "payment_file_id": r["id"],
        "format": r["format"],
        "filename": r["filename"],
        "content_type": r["content_type"],
        "charset": r["charset"],
        "sha256": r["sha256"],
        "byte_size": r["byte_size"],
        "payment_date": r["payment_date"],
        "employee_count": r["employee_count"],
        "total_amount": r["total_amount"],
        "generated_at": r["generated_at"],
        # The run's payment file version the file carries (crm#1219): a new version has new MsgId and EndToEndIds; 1 for
        # Bankgirot LB.
        "version": r["version"],
        # The person confirmed the earlier file was not approved at the bank: True on the row that made the version.
        "previous_not_approved_confirmed": r["previous_not_approved_confirmed"],
        "content": r["content"],
      }
      for r in trimmed
    ],
  }
