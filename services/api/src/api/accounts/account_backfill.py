"""Seed missing standard BAS accounts into a company's chart on demand (port of
src/lib/bookkeeping/account-backfill.ts).

A company chart starts minimal, and legitimate engine flows routinely reach accounts that exist in BAS 2026 but were
never added: öresavrundning on 3740 the first time a Bankgiro payment lands a sub-krona off, a first legal invoice on
6580. Failing the whole entry for that (AccountsNotInChartError) turns a standard account into a dead end, so the
engine backfills instead.

Deliberately conservative:
- Only accounts present in BAS_REFERENCE are seeded: unknown numbers stay missing and surface as
  AccountsNotInChartError in the caller.
- An account that exists but is INACTIVE is never touched: deactivation is a deliberate user choice, and silently
  reactivating would override it.
- A concurrent insert (unique violation) counts as success.
"""

import re
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import attempt, db_message, sqlstate
from api.accounts.sru_mapping import compute_sru_code

log = structlog.get_logger("account-backfill")

_EXISTING = text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:numbers)").bindparams(
  bindparam("numbers", type_=ARRAY(Text()))
)
_INSERT = text("""
  INSERT INTO chart_of_accounts (
    user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, sru_code,
    k2_excluded, plan_type, is_active, is_system_account, description, sort_order
  ) VALUES (
    :user_id, :company_id, :account_number, :account_name, :account_class, :account_group, :account_type, :normal_balance, :sru_code,
    :k2_excluded, 'full_bas', true, false, :description, :sort_order
  )
""")
_DIGITS = re.compile(r"[0-9]+")


async def backfill_standard_bas_accounts(session: AsyncSession, company_id: UUID, user_id: UUID, account_numbers: Sequence[str]) -> list[str]:
  """The account numbers that are now present and active because this call seeded them."""
  if not account_numbers:
    return []

  # Only standard BAS accounts qualify.
  candidates = [(num, ref) for num in account_numbers if (ref := get_bas_reference(num))]
  if not candidates:
    return []

  # Never resurrect rows that already exist (active or inactive): the caller saw them as missing because they are
  # inactive, and that stays their state.
  existing = await attempt(session, _EXISTING, {"c": company_id, "numbers": [num for num, _ in candidates]})
  if existing.error is not None:
    log.error("failed to check existing accounts before backfill", error=str(existing.error), companyId=str(company_id))
    return []
  existing_numbers = {row["account_number"] for row in existing.rows}
  to_insert = [(num, ref) for num, ref in candidates if num not in existing_numbers]
  if not to_insert:
    return []

  rows: list[dict[str, Any]] = [
    {
      "user_id": user_id,
      "company_id": company_id,
      "account_number": num,
      "account_name": ref["account_name"],
      "account_class": ref["account_class"],
      "account_group": ref["account_group"],
      "account_type": ref["account_type"],
      "normal_balance": ref["normal_balance"],
      "sru_code": ref["sru_code"] if ref["sru_code"] is not None else compute_sru_code(num),
      "k2_excluded": ref["k2_excluded"],
      "description": ref["description"],
      "sort_order": int(num) if _DIGITS.fullmatch(num) else None,
    }
    for num, ref in to_insert
  ]

  # One bulk insert, as the TS's: a refused row refuses the batch.
  inserted = await attempt(session, _INSERT, rows)
  numbers = [num for num, _ in to_insert]
  if inserted.error is not None:
    # Unique violation = another request seeded it concurrently: that's fine, the account exists now. Anything else:
    # log and let the caller's re-resolution decide what is still missing.
    if sqlstate(inserted.error) != "23505" and "duplicate" not in db_message(inserted.error):
      log.error("failed to backfill standard BAS accounts", error=str(inserted.error), companyId=str(company_id), accountNumbers=numbers)
      return []
  else:
    log.info("seeded standard BAS accounts on demand", companyId=str(company_id), accountNumbers=numbers)

  return numbers
