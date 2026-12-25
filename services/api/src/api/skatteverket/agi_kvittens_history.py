"""Every AGI kvittens Skatteverket returns, kept (src/extensions/general/skatteverket/lib/agi-kvittens-history.ts).

agi_declarations holds one row per redovisningsperiod and so one receipt, the latest. A correction is a complete replacement
declaration with its own kvittens, and a received document is kept as received (BFL 7 kap. 1 §): every read of the kvittenser
endpoint records all the receipts it returns in agi_kvittenser first, once per uuidKvittens, and only then moves
agi_declarations on."""

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_error_message
from api.skatteverket.token_store import written

type AgiKvittensRecorder = Literal["cron", "post-connect", "interactive"]
type AgiKvittens = Mapping[str, Any]


async def record_agi_kvittenser(
  session: AsyncSession, company_id: str, year: int, month: int, kvittenser: Sequence[AgiKvittens] | None, recorded_by: AgiKvittensRecorder
) -> str | None:
  """Record every kvittens with a uuidKvittens; a re-read is a no-op. Answers the database's message when the write failed."""
  by_id: dict[str, AgiKvittens] = {}
  for kvittens in kvittenser or []:
    uuid_kvittens = kvittens.get("uuidKvittens") if kvittens else None
    if isinstance(uuid_kvittens, str) and uuid_kvittens:
      by_id.setdefault(uuid_kvittens, kvittens)
  if not by_id:
    return None

  def signed_at(value: Any) -> str | None:
    """signeradTid when it is a timestamp; the raw value stays in `receipt`."""
    return value if value and js_date_parse(value) is not None else None

  rows = [
    {
      "c": company_id,
      "y": year,
      "m": month,
      "uuid": uuid_kvittens,
      "signed": signed_at(kvittens.get("signeradTid")),
      "receipt": json.dumps(kvittens),
      "by": recorded_by,
    }
    for uuid_kvittens, kvittens in by_id.items()
  ]

  async def write() -> None:
    await session.execute(
      text("""
        INSERT INTO agi_kvittenser (company_id, period_year, period_month, uuid_kvittens, signerad_tid, receipt, recorded_by)
        VALUES (:c, :y, :m, :uuid, CAST(CAST(:signed AS text) AS timestamptz), CAST(:receipt AS jsonb), :by)
        ON CONFLICT (company_id, uuid_kvittens) DO NOTHING
      """),
      rows,
    )

  try:
    await written(session, write)
  except DBAPIError as e:
    return pg_error_message(e)
  return None


async def read_agi_kvittens_receipts(session: AsyncSession, company_id: str, period_year: int, period_month: int) -> list[dict[str, str]]:
  """The period's recorded receipts, newest signing first. A failed read answers none: they complete the run-scoped view, they
  never gate it."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("""
          SELECT uuid_kvittens, signerad_tid, receipt FROM agi_kvittenser
          WHERE company_id = :c AND period_year = :y AND period_month = :m ORDER BY signerad_tid DESC NULLS LAST
        """),
        {"c": company_id, "y": period_year, "m": period_month},
      )
      rows = result.all()
  except DBAPIError:
    return []
  receipts = []
  for row in rows:
    stored = row.receipt if isinstance(row.receipt, dict) else {}
    receipt = {"kvittensnummer": row.uuid_kvittens}
    if stored.get("signeradAv"):
      receipt["signeradAv"] = stored["signeradAv"]
    # The raw string Skatteverket sent: it is what stamped agi_submitted_at.
    signed = stored.get("signeradTid") or (row.signerad_tid.isoformat() if row.signerad_tid else None)
    if signed:
      receipt["signeradTid"] = signed
    receipts.append(receipt)
  return receipts
