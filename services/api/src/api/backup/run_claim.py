"""The run claim on a destination's schedule record: one backup run per company and destination at a time (port of
src/extensions/general/cloud-backup/lib/run-claim.ts; withManualRunClaim, for the runs a person starts, comes with the
sync route, import_export.api.18).

The claim is `sync_started_at` (with `sync_started_by`) in the schedule's JSON value. Every write of the record is a
compare-and-set on the row's `updated_at`, which every write moves (update_updated_at_column): it lands only while the row
is the version the writer read. A second delivery of the cron therefore never writes an old copy over the first one's
result, and a schedule the person edits during a run keeps the edit. The version is the writing transaction's start, so
each write is committed on its own.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.backup.types import CloudSchedule

_PATCH_ATTEMPTS = 3
_ROW = "company_id = :company_id AND extension_id = 'cloud-backup' AND key = :key"


@dataclass(frozen=True, slots=True)
class ScheduleKey:
  company_id: UUID
  schedule_key: str


@dataclass(frozen=True, slots=True)
class ScheduleRow:
  """A schedule record and the row version (`updated_at`) it was read at."""

  value: CloudSchedule
  version: datetime


async def read_schedule_row(session: AsyncSession, key: ScheduleKey) -> ScheduleRow | None:
  """readScheduleRow: the record as stored now, or None when the destination has none."""
  found = await session.execute(text(f"SELECT value, updated_at FROM extension_data WHERE {_ROW}"), {"company_id": key.company_id, "key": key.schedule_key})
  row = found.one_or_none()
  return ScheduleRow(row.value, row.updated_at) if row is not None and row.value else None


async def write_schedule_at_version(
  session: AsyncSession, key: ScheduleKey, version: datetime, value: CloudSchedule, *, user_id: UUID | None = None
) -> datetime | None:
  """writeScheduleAtVersion: write the record only while it is still the version read. The new version, or None when
  someone else wrote first. `user_id` also makes that member its owner, who gets the failure mail."""
  owner = ", user_id = :user_id" if user_id else ""
  written = await session.execute(
    text(f"UPDATE extension_data SET value = CAST(:value AS jsonb){owner} WHERE {_ROW} AND updated_at = :version RETURNING updated_at"),
    {"company_id": key.company_id, "key": key.schedule_key, "version": version, "value": json.dumps(value), **({"user_id": user_id} if user_id else {})},
  )
  return written.scalar_one_or_none()


async def patch_schedule_row(
  session: AsyncSession, key: ScheduleKey, known: ScheduleRow, patch: Callable[[CloudSchedule], CloudSchedule | None], *, user_id: UUID | None = None
) -> Literal["written", "left", "gone", "lost"]:
  """patchScheduleRow: change fields of the record as it is now, starting from `known` and reading it again whenever
  someone else wrote in between. 'left': `patch` declined the record as it is. 'gone': the destination was disconnected.
  'lost': every try lost to another writer."""
  row = known
  for _ in range(_PATCH_ATTEMPTS):
    value = patch(row.value)
    if value is None:
      return "left"
    if await write_schedule_at_version(session, key, row.version, value, user_id=user_id) is not None:
      return "written"
    current = await read_schedule_row(session, key)
    if current is None:
      return "gone"
    row = current
  return "lost"
