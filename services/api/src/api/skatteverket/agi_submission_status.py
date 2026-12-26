"""The AGI submission record the run page renders (src/extensions/general/skatteverket/lib/agi-submission-status.ts).

`agi_submission_{period}` in extension_data is the in-flight cache. The kvittens reconciliation deletes it when it promotes the
declaration and writes the receipt to agi_declarations instead, the normal outcome for anyone who signs at an unhurried pace, so
the receipt is read from there when the cache is gone (#1597): kvittensnummer, signatory and signing time are the verification chain
of the filing (BFL 5 kap 6 §). Records keep api.salary.agi_submission_state's keys."""

import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import json_parse
from api.events.pg_timestamptz import postgres_json_timestamptz
from api.skatteverket.agi_kvittens_history import read_agi_kvittens_receipts

_PERIOD = re.compile(r"[0-9]{6}")


def parse_cached_agi_submission(cached: Any) -> dict[str, Any] | None:
  """The stored value, a JSON string; a corrupt one reads as no record."""
  if isinstance(cached, str):
    try:
      cached = json_parse(cached)
    except ValueError:
      return None
  return cached if isinstance(cached, dict) else None


def agi_submission_from_declaration(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
  """A `signed` record from the agi_declarations row, or None when it carries no receipt.

  Deliberately without `salaryRunId`: regenerating the AGI for a correction points the period's single row at the correction run
  while the stored kvittens still belongs to the original. resolve_run_agi_submission decides ownership from the times instead."""
  if not row or not row["kvittensnummer"] or row["status"] not in ("submitted", "accepted"):
    return None
  response = row["response_data"] or {}
  signerad_tid = response.get("signeradTid")
  record: dict[str, Any] = {
    "status": "signed",
    "kvittensnummer": row["kvittensnummer"],
    # Without signeradTid the stamp is our reconciliation time, an upper bound: the panel says so.
    "submittedAtEstimated": response.get("submittedAtEstimated") is True or not signerad_tid,
    "source": "declaration",
  }
  if response.get("signeradAv"):
    record["signeradAv"] = response["signeradAv"]
  if signerad_tid:
    record["signeradTid"] = signerad_tid
  if row["submitted_at"]:
    record["submittedAt"] = record["updatedAt"] = postgres_json_timestamptz(row["submitted_at"])
  return record


async def read_agi_submission_status(session: AsyncSession, company_id: str, period: str, cached: Any) -> dict[str, Any] | None:
  """The period's record: the cache when present, otherwise the receipt on agi_declarations. Either way with every kvittens
  recorded for the period (`receipts`), so the original of a corrected month still finds its own."""
  from_cache = parse_cached_agi_submission(cached)
  record = {**from_cache, "source": "cache"} if from_cache is not None else None
  if not _PERIOD.fullmatch(period):
    return record
  year, month = int(period[:4]), int(period[4:])
  if record is None:
    result = await session.execute(
      text("""
        SELECT status, kvittensnummer, submitted_at, response_data FROM agi_declarations
        WHERE company_id = :c AND period_year = :y AND period_month = :m
      """),
      {"c": company_id, "y": year, "m": month},
    )
    row = result.mappings().one_or_none()
    record = agi_submission_from_declaration(dict(row) if row else None)
  receipts = await read_agi_kvittens_receipts(session, company_id, year, month)
  return {**(record or {}), "receipts": receipts} if receipts else record
