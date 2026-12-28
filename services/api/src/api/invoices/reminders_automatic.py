"""Automatic reminders (src/lib/reminders/automatic.ts, accounted#104). By default every day's reminders wait in Att göra for a
person. Once a company's last CLEAN_BATCHES_FOR_AUTOMATIC batches since reminders went on were approved without changes
(clean_batch_streak), it is offered to let the batch send itself: then the reminders whose bank check passed, for invoices
issued and delivered from Fortknox, go out by themselves, and anything else (a bank not synced in 24 hours or none connected,
an imported invoice) still waits for a person. Turned off in the same places, and whenever reminders are turned off
(guard_reminders_automatic)."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import read_row, read_rows, update_rows
from api.invoices.reminders_batch import REMINDER_BATCH_ITEM_KIND, REMINDER_BATCH_TYPE
from api.models.tenancy import CompanySettings

CLEAN_BATCHES_FOR_AUTOMATIC = 3
"""Approved batches in a row, without changes, before automatic sending is offered."""

# Decided batches read when counting the streak. More than the streak: a batch that only listed invoices (nothing staged to
# send) is passed over.
_STREAK_LOOKBACK = CLEAN_BATCHES_FOR_AUTOMATIC * 5


class AutomaticReminderState(TypedDict):
  # Automatic sending is on.
  on: bool
  since: str | None
  # The last CLEAN_BATCHES_FOR_AUTOMATIC batches were approved without changes.
  eligible: bool
  # Clean batches in a row, newest first, up to CLEAN_BATCHES_FOR_AUTOMATIC.
  cleanStreak: int


class SetAutomaticDone(TypedDict):
  ok: Literal[True]
  state: AutomaticReminderState


class SetAutomaticRefused(TypedDict):
  ok: Literal[False]
  code: Literal["REMINDERS_OFF", "REMINDERS_AUTOMATIC_NOT_YET"]


type SetAutomaticOutcome = SetAutomaticDone | SetAutomaticRefused


def _count(value: Any) -> float | None:
  return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _is_clean(batch: Mapping[str, Any]) -> bool:
  skipped = batch["skipped"]
  changed = isinstance(skipped, list) and any(isinstance(s, Mapping) and s.get("reason") == "changed" for s in skipped)
  return batch["status"] == "committed" and (_count(batch["sent_count"]) or 0) >= 1 and not changed


async def clean_batch_streak(session: AsyncSession, company_id: UUID | str) -> int:
  """How many of the company's latest decided reminder batches in a row were approved without changes, counting only batches
  staged since reminders were last turned on (company_settings.reminders_enabled_at). Clean: committed, at least one reminder
  sent, nothing taken out, and nothing found changed at the send. A rejected batch, or one that sent nothing, ends the streak.
  A batch that only listed invoices counts neither way."""
  company = str(company_id)
  settings = await read_row(session, "SELECT reminders_enabled_at FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company)
  # Reminders off: no streak, and turning them on again starts a new one.
  if settings is None or not settings["reminders_enabled_at"]:
    return 0
  batches = await read_rows(
    session,
    """SELECT id, status, preview_data->'item_count' AS item_count, result_data->'sent_count' AS sent_count, result_data->'skipped' AS skipped
       FROM pending_operations
       WHERE company_id = CAST(:c AS uuid) AND operation_type = :type AND status IN ('committed', 'rejected')
         AND created_at > (SELECT reminders_enabled_at FROM company_settings WHERE company_id = CAST(:c AS uuid))
       ORDER BY created_at DESC LIMIT :lookback""",
    c=company,
    type=REMINDER_BATCH_TYPE,
    lookback=_STREAK_LOOKBACK,
  )
  committed: list[str] = []
  for batch in batches:
    if _count(batch["item_count"]) == 0:
      continue
    if not _is_clean(batch):
      break
    committed.append(batch["id"])
    if len(committed) == CLEAN_BATCHES_FOR_AUTOMATIC:
      break
  if not committed:
    return 0
  removals = await read_rows(
    session,
    """SELECT DISTINCT pending_operation_id FROM collection_batch_removals
       WHERE company_id = CAST(:c AS uuid) AND kind = :kind AND pending_operation_id = ANY(CAST(:ids AS uuid[]))""",
    c=company,
    kind=REMINDER_BATCH_ITEM_KIND,
    ids=committed,
  )
  changed = {r["pending_operation_id"] for r in removals}
  return next((index for index, batch_id in enumerate(committed) if batch_id in changed), len(committed))


async def load_automatic_reminder_state(session: AsyncSession, company_id: UUID | str) -> AutomaticReminderState:
  """loadAutomaticReminderState."""
  settings = await read_row(session, "SELECT reminders_automatic_at FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=str(company_id))
  since = settings["reminders_automatic_at"] if settings else None
  streak = await clean_batch_streak(session, company_id)
  return {"on": since is not None, "since": since, "eligible": streak >= CLEAN_BATCHES_FOR_AUTOMATIC, "cleanStreak": streak}


async def set_automatic_reminders(session: AsyncSession, *, company_id: UUID, enabled: bool, user_id: UUID, now: datetime) -> SetAutomaticOutcome:
  """setAutomaticReminders: turn automatic sending on or off for a company. On needs reminders on and the clean batches; off
  always works. The caller has checked that the person is an owner or administrator."""
  if enabled:
    settings = await read_row(session, "SELECT send_invoice_reminders FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=str(company_id))
    if settings is None or settings["send_invoice_reminders"] is not True:
      return {"ok": False, "code": "REMINDERS_OFF"}
    if await clean_batch_streak(session, company_id) < CLEAN_BATCHES_FOR_AUTOMATIC:
      return {"ok": False, "code": "REMINDERS_AUTOMATIC_NOT_YET"}
  values = {"reminders_automatic_at": now if enabled else None, "reminders_automatic_by": user_id if enabled else None}
  # guard_reminders_automatic keeps a member's own write from moving the columns: Accounted wrote them with the service role,
  # which is a transaction without a user here.
  async with session.begin_nested():
    member = (await session.execute(text("SELECT current_setting('app.user_id', true)"))).scalar_one()
    set_user = text("SELECT set_config('app.user_id', :u, true)")
    await session.execute(set_user, {"u": ""})
    await update_rows(session, CompanySettings, values, CompanySettings.company_id == company_id)
    await session.execute(set_user, {"u": member or ""})
  return {"ok": True, "state": await load_automatic_reminder_state(session, company_id)}
