"""The cloud backup's extension_data rows for the tests (the counterpart of cloud-backup/lib/__tests__/schedule-record.ts,
which kept one record in memory behind a fake compare-and-set; here the real one runs)."""

import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from api.backup import run_claim
from api.backup.run_claim import ScheduleKey, ScheduleRow
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SCHEDULE: dict[str, Any] = {"enabled": True, "hour_utc": 3, "last_auto_sync_at": None, "last_auto_sync_status": None, "last_auto_sync_error": None}
_ROW = "company_id = :c AND extension_id = 'cloud-backup' AND key = :k"


async def move_versions(session: AsyncSession) -> None:
  """A test is one transaction, where now() stands still; in production every write is its own."""
  await session.execute(
    text("CREATE FUNCTION pg_temp.move_version() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.updated_at = clock_timestamp(); RETURN NEW; END $$")
  )
  await session.execute(text("CREATE TRIGGER zz_move_version BEFORE UPDATE ON extension_data FOR EACH ROW EXECUTE FUNCTION pg_temp.move_version()"))


class Records:
  def __init__(self, session: AsyncSession, company: UUID, user_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user_id, self._monkeypatch = session, company, user_id, monkeypatch

  async def store(self, key: str, value: dict[str, Any], *, company: UUID | None = None, user_id: UUID | None = None) -> None:
    await self.session.execute(
      text("INSERT INTO extension_data (company_id, user_id, extension_id, key, value) VALUES (:c, :u, 'cloud-backup', :k, CAST(:v AS jsonb))"),
      {"c": company or self.company, "u": user_id or self.user_id, "k": key, "v": json.dumps(value)},
    )

  async def stored(self, key: str = "google_drive_schedule") -> Any:
    return await self.session.scalar(text(f"SELECT value FROM extension_data WHERE {_ROW}"), {"c": self.company, "k": key})

  async def owner(self, key: str = "google_drive_schedule") -> UUID | None:
    return await self.session.scalar(text(f"SELECT user_id FROM extension_data WHERE {_ROW}"), {"c": self.company, "k": key})

  async def keys(self) -> list[str]:
    return list(await self.session.scalars(text("SELECT key FROM extension_data WHERE company_id = :c ORDER BY key COLLATE \"C\""), {"c": self.company}))

  async def write_elsewhere(self, key: str = "google_drive_schedule", **change: Any) -> None:
    """Another run, or the person, writes the record."""
    changed = {"c": self.company, "k": key, "v": json.dumps(change)}
    await self.session.execute(text(f"UPDATE extension_data SET value = value || CAST(:v AS jsonb) WHERE {_ROW}"), changed)

  async def remove(self, key: str = "google_drive_schedule") -> None:
    await self.session.execute(text(f"DELETE FROM extension_data WHERE {_ROW}"), {"c": self.company, "k": key})

  def after_read(self, hook: Callable[[], Awaitable[None]], *, every: bool = False) -> None:
    """Runs `hook` right after the next read of a schedule record (or after every one)."""
    real = run_claim.read_schedule_row

    async def read(session: AsyncSession, key: ScheduleKey) -> ScheduleRow | None:
      row = await real(session, key)
      if not every:
        self._monkeypatch.setattr(run_claim, "read_schedule_row", real)
      await hook()
      return row

    self._monkeypatch.setattr(run_claim, "read_schedule_row", read)
