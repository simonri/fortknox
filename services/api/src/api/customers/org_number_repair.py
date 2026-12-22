"""The personnummer repair (port of src/lib/customers/org-number-repair.ts), run by `api.cli parties
repair-customer-personal-number-in-org-number` and, on a schedule, by the cron customers/personal-number-repair.

A customer_type='individual' row must not carry an org number: a privatperson has none, and its personnummer belongs
encrypted in personal_number. Rows written before every write path enforced that hold the personnummer in plaintext in
org_number. plan_org_number_repair decides, per row, what the repair does; repair_individual_org_numbers selects,
counts and writes.

The decision is pure: the caller passes the decrypt function. A run reports counts only, never a value or an id.
"""

import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal, get_args
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.zod import js_trim
from api.customers.personal_number_shape import looks_like_swedish_personal_number, normalize_rerouted_personal_number, personal_number_digits
from api.customers.protect_personal_number import encrypt_customer_personal_number, reveal_stored_customer_personal_number
from api.models.parties import Customer
from api.models.platform import AuditLog, AuditLogActorType

# - move: personal_number is empty; the org number is encrypted into it and org_number is cleared.
# - clear_same: personal_number already holds the same personnummer; org_number is cleared.
# - clear_differ: personal_number holds a different personnummer; the stored one wins (it was entered in the field
#   meant for it) and org_number is cleared. Counted so the operator sees how many.
# - skip_unreadable: the stored personal_number cannot be decrypted, so same and differ cannot be told apart; the row
#   is left alone.
# - skip_not_personal_number: org_number is not a personnummer (a business filed as an individual, or a typo); the row
#   is left alone for a manual decision.
type OrgNumberRepairAction = Literal["move", "clear_same", "clear_differ", "skip_unreadable", "skip_not_personal_number"]

ORG_NUMBER_REPAIR_ACTIONS: tuple[OrgNumberRepairAction, ...] = get_args(OrgNumberRepairAction.__value__)

_WRITING_ACTIONS = frozenset({"move", "clear_same", "clear_differ"})


def is_writing_action(action: OrgNumberRepairAction) -> bool:
  return action in _WRITING_ACTIONS


def plan_org_number_repair(
  *, customer_type: str | None, org_number: str | None, personal_number: str | None, decrypt: Callable[[str], str]
) -> OrgNumberRepairAction | None:
  """The action for one row, or None when the row is out of scope: not an individual, or no org number (null or
  blank, which is no number at all). `personal_number` is the ciphertext as stored (or legacy plaintext)."""
  if customer_type != "individual":
    return None
  if org_number is None or js_trim(org_number) == "":
    return None
  if not looks_like_swedish_personal_number(org_number):
    return "skip_not_personal_number"
  if not personal_number:
    return "move"
  try:
    stored = decrypt(personal_number)
  except Exception:
    # Undecryptable is the answer itself: the row is counted and left alone.
    return "skip_unreadable"
  return "clear_same" if personal_number_digits(stored) == personal_number_digits(org_number) else "clear_differ"


def count_org_number_repair_actions(actions: Iterable[OrgNumberRepairAction]) -> dict[OrgNumberRepairAction, int]:
  """Counts per action; every action is present, zero when unused."""
  counts = dict.fromkeys(ORG_NUMBER_REPAIR_ACTIONS, 0)
  for action in actions:
    counts[action] += 1
  return counts


@dataclass(slots=True)
class OrgNumberRepairRun:
  # Individuals with a non-blank org_number, and their companies.
  individuals: int
  companies: int
  counts: dict[OrgNumberRepairAction, int]
  written: int = 0
  # Rows that changed between the read and the guarded write: skipped.
  changed_underneath: int = 0
  # Failed writes by error code.
  failed: dict[str, int] = field(default_factory=dict)
  # Why the run stopped before trying every writing row: the deadline, or a failed audit_log insert, which leaves the
  # last written row without its audit row (audit_error holds the code).
  stopped: Literal["deadline", "audit_failed"] | None = None
  audit_error: str | None = None


@dataclass(frozen=True, slots=True)
class _RepairRow:
  id: UUID
  company_id: UUID
  user_id: UUID
  customer_type: str
  org_number: str
  personal_number: str | None


def _error_code(error: DBAPIError) -> str:
  return getattr(error.orig, "sqlstate", None) or "unknown"


async def _noop() -> None:
  return None


async def repair_individual_org_numbers(
  session: AsyncSession,
  *,
  apply: bool,
  actor_label: str,
  company_id: UUID | None = None,
  deadline: float | None = None,
  checkpoint: Callable[[], Awaitable[None]] = _noop,
) -> OrgNumberRepairRun:
  """Decides every individual with a non-blank org_number and, with apply, writes the decision. Every write is guarded
  on the exact values the decision was made on, so a concurrent edit or a re-run never double-applies; a row that
  changed underneath is counted as skipped. Safe to re-run.

  `deadline` is epoch ms after which no further row is written. `checkpoint` commits after each statement, as each
  PostgREST call did."""
  query = (
    select(Customer.id, Customer.company_id, Customer.user_id, Customer.customer_type, Customer.org_number, Customer.personal_number)
    .where(Customer.customer_type == "individual", Customer.org_number.is_not(None))
    .order_by(Customer.id)
  )
  if company_id is not None:
    query = query.where(Customer.company_id == company_id)

  planned: list[tuple[_RepairRow, OrgNumberRepairAction]] = []
  for found in (await session.execute(query)).all():
    row = _RepairRow(*found)
    action = plan_org_number_repair(
      customer_type=row.customer_type,
      org_number=row.org_number,
      personal_number=row.personal_number,
      decrypt=lambda stored: reveal_stored_customer_personal_number(stored) or "",
    )
    if action is not None:
      planned.append((row, action))

  run = OrgNumberRepairRun(
    individuals=len(planned),
    companies=len({row.company_id for row, _ in planned}),
    counts=count_org_number_repair_actions(action for _, action in planned),
  )
  if not apply:
    return run

  for row, action in planned:
    if not is_writing_action(action):
      continue
    if deadline is not None and time.time() * 1000 >= deadline:
      run.stopped = "deadline"
      break

    values: dict[str, str | None] = {"org_number": None}
    if action == "move":
      values["personal_number"] = encrypt_customer_personal_number(normalize_rerouted_personal_number(row.org_number))
      stored_guard = Customer.personal_number.is_(None)
    else:
      stored_guard = Customer.personal_number == row.personal_number
    statement = (
      update(Customer)
      .where(
        Customer.id == row.id,
        Customer.company_id == row.company_id,
        Customer.customer_type == "individual",
        Customer.org_number == row.org_number,
        stored_guard,
      )
      .values(**values)
      .returning(Customer.id)
      .execution_options(synchronize_session=False)
    )
    try:
      async with session.begin_nested():
        updated = (await session.execute(statement)).scalars().all()
    except DBAPIError as e:
      # The code only: a message or detail could quote the row.
      code = _error_code(e)
      run.failed[code] = run.failed.get(code, 0) + 1
      continue
    await checkpoint()
    if not updated:
      run.changed_underneath += 1
      continue
    run.written += 1

    # The per-row trace (BFNAR 2013:2 p. 9.16): ids and the action only, no personnummer and no ciphertext. actor_type
    # 'system' so it never reads as something the company's user did. Not one transaction with the update, so a failed
    # audit row stops the run at once: at most one repaired row is left without its trace, and the caller reports it.
    try:
      async with session.begin_nested():
        await session.execute(
          insert(AuditLog).values(
            user_id=row.user_id,
            company_id=row.company_id,
            action="UPDATE",
            table_name="customers",
            record_id=row.id,
            actor_id=None,
            actor_type=AuditLogActorType.SYSTEM,
            actor_label=actor_label,
            old_state={"org_number_set": True},
            new_state={"org_number": None, "personal_number_set": True, "repair_action": action},
            description=f"Individual customer: org_number cleared ({action}); the personnummer is held encrypted in personal_number",
          )
        )
    except DBAPIError as e:
      run.stopped = "audit_failed"
      run.audit_error = _error_code(e)
      break
    await checkpoint()
  return run
