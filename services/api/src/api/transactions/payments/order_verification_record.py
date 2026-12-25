"""The stored verification record, company_payment_verifications (port of src/lib/payments/orders/verification-record.ts, ported early
by banking.api.14): what the provider last answered about the company and the current form link. Every provider answer is written here
(order_availability and the cron sweep), so readers that must not call the provider (the worklist, the signing link door) can still
say where the company stands.

The form URL is the sensitive column: this module never selects it, and nothing here logs it. A failed read or write raises and leaves
the session usable."""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.transactions.payments.order_verification_state import (
  FORM_OUT_STATES,
  VERIFICATION_LINK_TTL,
  ProviderVerificationStatus,
  derive_verification_state,
  verification_link_expires_at,
)

VERIFICATION_RECORD_COLUMNS = "company_id, status, valid_until, checked_at, link_created_at, link_expires_at, handed_off_at, started_by, updated_at"
"""Never link_url."""

VERIFICATION_REFRESH_AFTER = timedelta(hours=6)
"""A stored answer older than this is asked again on the next read that cares."""


async def read_verification_record(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  async with session.begin_nested():
    row = (
      (await session.execute(text(f"SELECT {VERIFICATION_RECORD_COLUMNS} FROM company_payment_verifications WHERE company_id = :c"), {"c": company_id}))
      .mappings()
      .one_or_none()
    )
  return pg_row(row) if row is not None else None


def verification_needs_refresh(record: Mapping[str, Any] | None, now: datetime | None = None, force: bool = False) -> bool:
  """Whether the provider should be asked: the caller asks, nothing is on file, the answer is older than VERIFICATION_REFRESH_AFTER,
  or a form is out (a person may have just signed it, and the answer is what they wait for)."""
  now = now or datetime.now(UTC)
  if force or record is None or not record["checked_at"]:
    return True
  if now - datetime.fromisoformat(record["checked_at"]) >= VERIFICATION_REFRESH_AFTER:
    return True
  return derive_verification_state(record, now)["state"] in FORM_OUT_STATES


async def record_verification_check(
  session: AsyncSession, company_id: UUID | str, *, status: ProviderVerificationStatus, valid_until: str | None, checked_at: datetime
) -> None:
  """Store what the provider answered. Insert or update; the link columns are left as they are."""
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO company_payment_verifications (company_id, status, valid_until, checked_at) VALUES (:c, :status, :valid_until, :checked_at)
        ON CONFLICT (company_id) DO UPDATE SET status = EXCLUDED.status, valid_until = EXCLUDED.valid_until, checked_at = EXCLUDED.checked_at
      """),
      {"c": company_id, "status": status, "valid_until": date.fromisoformat(valid_until) if valid_until else None, "checked_at": checked_at},
    )


async def record_verification_link(
  session: AsyncSession, company_id: UUID | str, *, url: str, created_at: datetime, started_by: UUID | str | None, handed_off: bool
) -> str:
  """Store a form link just created at the provider and answer when it expires. A new link is a new form: the hand-off mark
  (`handed_off`: the form goes to a firmatecknare rather than being opened here) follows this link, never an earlier one."""
  async with session.begin_nested():
    await session.execute(
      text("""
        INSERT INTO company_payment_verifications (company_id, link_url, link_created_at, link_expires_at, handed_off_at, started_by)
        VALUES (:c, :url, :created, :expires, :handed_off, :started_by)
        ON CONFLICT (company_id) DO UPDATE SET link_url = EXCLUDED.link_url, link_created_at = EXCLUDED.link_created_at,
          link_expires_at = EXCLUDED.link_expires_at, handed_off_at = EXCLUDED.handed_off_at, started_by = EXCLUDED.started_by
      """),
      {
        "c": company_id,
        "url": url,
        "created": created_at,
        "expires": created_at + VERIFICATION_LINK_TTL,
        "handed_off": created_at if handed_off else None,
        "started_by": started_by,
      },
    )
  return verification_link_expires_at(created_at)
