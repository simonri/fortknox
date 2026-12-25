"""What the settings section "Attest" reads and writes beside the policy: port of
src/lib/supplier-invoices/attest-settings.ts (ported early by purchasing.api.07)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.auth.invoicer_role import is_attest_role
from api.auth.service import is_company_admin
from api.common.dates import today_iso_stockholm
from api.supplier_invoices.attest_policy_read import (
  load_accounting_method,
  load_attest_limits,
  load_attest_policy,
  load_attest_substitutes,
  load_project_values,
  read_rows,
)
from api.supplier_invoices.attest_service import load_attest_people

_SUBSTITUTE_KEYS = ("id", "user_id", "substitute_user_id", "starts_on", "ends_on")


async def _mail_enabled(session: AsyncSession, user_id: UUID | str) -> bool:
  """The user's own switch for the attest mail; on without a row, and when it cannot be read."""
  prefs = await attempt(session, "SELECT attest_request_email_enabled FROM notification_settings WHERE user_id = CAST(:u AS uuid)", {"u": str(user_id)})
  return prefs.first is None or prefs.first["attest_request_email_enabled"] is not False


async def load_attest_settings_view(session: AsyncSession, company_id: UUID, user_id: UUID | str) -> dict[str, Any]:
  """The policy; the members who may be attesters (everyone who may write, and viewers, who attest only what the policy
  asks of them); their limits in SEK (None = no limit, someone missing has none); the company's projects for the
  förattest per project; the substitutes that run now or later, soonest first; whether the signed-in user may edit the
  policy; and their own switch for the attest mail. Kontantmetoden has no attest step: `accounting_method` lets the
  section say so."""
  today = today_iso_stockholm()
  members = await read_rows(session, "SELECT user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  roles = {str(row["user_id"]): row["role"] for row in members if is_attest_role(row["role"])}
  people = await load_attest_people(session, roles)
  substitutes = await load_attest_substitutes(session, company_id, today)
  return {
    "policy": await load_attest_policy(session, company_id, today),
    "candidates": [{**people[user], "role": role} for user, role in roles.items()],
    "limits": await load_attest_limits(session, company_id),
    "projects": await load_project_values(session, company_id),
    "substitutes": [{**{key: row[key] for key in _SUBSTITUTE_KEYS}, "active": row["starts_on"] <= today} for row in substitutes],
    "user_id": str(user_id),
    "can_edit": await is_company_admin(session, company_id),
    "mail_enabled": await _mail_enabled(session, user_id),
    "accounting_method": await load_accounting_method(session, company_id),
  }


async def save_attest_mail_preference(session: AsyncSession, user_id: UUID | str, enabled: bool) -> None:
  """Switch the attest mail on or off for the signed-in user: their own notification_settings row."""
  result = await attempt(
    session,
    """INSERT INTO notification_settings (user_id, attest_request_email_enabled) VALUES (CAST(:u AS uuid), :on)
       ON CONFLICT (user_id) DO UPDATE SET attest_request_email_enabled = EXCLUDED.attest_request_email_enabled""",
    {"u": str(user_id), "on": enabled},
  )
  if result.error is not None:
    raise result.error
