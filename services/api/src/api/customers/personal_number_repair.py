"""Repair: move an individual customer's personnummer out of customers.org_number into customers.personal_number
(encrypted). Port of scripts/repair-customer-personal-number-in-org-number.ts; the command is
`api.cli parties repair-customer-personal-number-in-org-number [--confirm] [--company <uuid>]`.

WHY: Accounted's MCP gnubok_create_customer tool once had no personal_number input, and the v1 REST docs said
org_number was "accepted as input" for individuals, while nothing masks org_number. So a customer_type='individual'
row could carry its personnummer in org_number, where the customer lists and the v1 detail showed it raw (GDPR art.
5.1 c). Every write path now moves such a value into personal_number; this repairs rows already in the database
(Fortknox starts fresh, but imported registers can still bring such rows).

Selection: customer_type='individual' AND org_number has Swedish personnummer shape
(api.customers.personal_number_shape). Legal-entity org numbers never match (month position >= 20), so an individual
carrying a real organisationsnummer is left alone.

Per row:
  - personal_number NULL        -> personal_number = encrypt(org_number), org_number = NULL
  - personal_number already set -> org_number = NULL only (the stored personnummer wins; the duplicate is reported)

Idempotent: a repaired row no longer matches the selection, and every update is guarded on the exact org_number
value, so a re-run or a concurrent edit can never double-apply. Each row is its own write (a savepoint, then the
checkpoint), so one failed row is reported and the rest still run, as each PostgREST update did. Never prints a
personnummer; rows are reported by id and company.
"""

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.customers.personal_number_shape import normalize_rerouted_personal_number, org_number_holds_personal_number
from api.customers.protect_personal_number import encrypt_customer_personal_number
from api.models.parties import Customer
from api.settings import settings

ACTOR_LABEL = "repair-customer-personal-number-in-org-number"

# The key salary's personnummer encryption reads (Accounted's PERSONNUMMER_ENCRYPTION_KEY), bare or with the
# FORTKNOX_ prefix.
KEY_NAMES = ("PERSONNUMMER_ENCRYPTION_KEY", "FORTKNOX_PERSONNUMMER_ENCRYPTION_KEY")

MISSING_KEY_MESSAGE = (
  "Missing PERSONNUMMER_ENCRYPTION_KEY. Refusing to write so rows are not encrypted with the dev fallback key "
  + "(set it in the deployment environment, or for this run)."
)


def encryption_key_configured() -> bool:
  """Whether the real personnummer key is set: the process environment, or the settings (a field, or an extra the env
  file carried)."""
  extra = settings.model_extra or {}
  for name in KEY_NAMES:
    field = name.removeprefix("FORTKNOX_")
    if os.environ.get(name) or getattr(settings, field, None) or extra.get(field.lower()) or extra.get(name.lower()):
      return True
  return False


@dataclass(frozen=True, slots=True)
class CandidateRow:
  id: UUID
  company_id: UUID
  customer_type: str
  org_number: str | None
  personal_number: str | None


@dataclass(frozen=True, slots=True)
class RepairResult:
  candidates: int
  affected: int
  moved: int
  cleared: int
  skipped: int
  failed: int


async def _noop() -> None:
  return None


async def repair_customer_personal_numbers(
  session: AsyncSession,
  *,
  confirm: bool,
  only_company: str | None = None,
  target: str = "",
  log: Callable[[str], None] = print,
  warn: Callable[[str], None] = print,
  checkpoint: Callable[[], Awaitable[None]] = _noop,
) -> RepairResult:
  """The dry run (read-only) or, with confirm, the writes. Prints what the TS printed."""
  log(f"Target: {target}   mode: {'WRITE (--confirm)' if confirm else 'DRY RUN (read-only)'}" + (f"   company: {only_company}" if only_company else ""))

  query = (
    select(Customer.id, Customer.company_id, Customer.customer_type, Customer.org_number, Customer.personal_number)
    .where(Customer.customer_type == "individual", Customer.org_number.is_not(None))
    .order_by(Customer.id)
  )
  if only_company:
    query = query.where(Customer.company_id == only_company)
  candidates = [CandidateRow(*row) for row in (await session.execute(query)).all()]

  affected = [r for r in candidates if org_number_holds_personal_number(r.customer_type, r.org_number)]
  to_move = [r for r in affected if not r.personal_number]
  to_clear = [r for r in affected if r.personal_number]
  companies = {r.company_id for r in affected}

  log(
    f"Individual rows with org_number: {len(candidates)}; personnummer-shaped: {len(affected)} "
    + f"across {len(companies)} companies (move: {len(to_move)}, clear-duplicate: {len(to_clear)})."
  )
  for r in affected:
    log(f"  {'CLEAR' if r.personal_number else 'MOVE '}  customer {r.id}  company {r.company_id}")

  if not confirm:
    log("Dry run: no writes performed. Re-run with --confirm to apply.")
    return RepairResult(len(candidates), len(affected), 0, 0, 0, 0)

  moved = cleared = skipped = failed = 0
  for r in affected:
    assert r.org_number is not None
    # Guard on the exact current value: a concurrent edit or a re-run cannot double-apply, and a row that changed
    # underneath is skipped, not clobbered. The encryption runs before the write, as the TS built its payload: a key
    # problem fails the whole run, not one row.
    values: dict[str, str | None] = {"org_number": None}
    if not r.personal_number:
      values["personal_number"] = encrypt_customer_personal_number(normalize_rerouted_personal_number(r.org_number))
    statement = (
      update(Customer)
      .where(Customer.id == r.id, Customer.company_id == r.company_id, Customer.org_number == r.org_number)
      .values(**values)
      .returning(Customer.id)
      .execution_options(synchronize_session=False)
    )
    try:
      async with session.begin_nested():
        updated = (await session.execute(statement)).scalars().all()
    except DBAPIError as e:
      warn(f"  FAILED customer {r.id}: {e.orig if e.orig is not None else e}")
      failed += 1
      continue
    await checkpoint()
    if not updated:
      skipped += 1
      continue
    if r.personal_number:
      cleared += 1
    else:
      moved += 1
  log(f"Done. moved: {moved}, cleared duplicate org_number: {cleared}, skipped (changed underneath): {skipped}.")
  return RepairResult(len(candidates), len(affected), moved, cleared, skipped, failed)
