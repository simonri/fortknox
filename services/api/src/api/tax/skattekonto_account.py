"""The skattekonto's ledger account per company (migration 20261015030000, PH 175): 1630, or 2012 for an enskild firma
that runs it in eget kapital. The three python_service functions of the migration; each read the rows as their caller
(SECURITY INVOKER), so someone who is not a member of the company sees none of it and gets the answer for no rows."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_MAY_READ = "(app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:c AS uuid)))"

_RESOLVED = text(f"""
  SELECT COALESCE((
    SELECT CASE WHEN COALESCE(cs.entity_type, c.entity_type) = 'enskild_firma' AND cs.skattekonto_account = '2012' THEN '2012' ELSE '1630' END
    FROM companies c LEFT JOIN company_settings cs ON cs.company_id = c.id
    WHERE c.id = :c AND {_MAY_READ}
    LIMIT 1
  ), '1630')
""")

_BOOKED_ON = f"""
  EXISTS (
    SELECT 1 FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = :c AND {_MAY_READ} AND e.status IN ('posted', 'reversed') AND l.account_number = '%s'
  )
"""
_DERIVED = text(f"SELECT CASE WHEN {_BOOKED_ON % '1630'} THEN '1630' WHEN {_BOOKED_ON % '2012'} THEN '2012' END")

_IS_ENSKILD_FIRMA = text(f"""
  SELECT EXISTS (
    SELECT 1 FROM companies c LEFT JOIN company_settings cs ON cs.company_id = c.id
    WHERE c.id = :c AND {_MAY_READ} AND COALESCE(cs.entity_type, c.entity_type) = 'enskild_firma'
  )
""")


async def company_skattekonto_account(session: AsyncSession, company_id: UUID | str) -> str:
  """`company_skattekonto_account(p_company_id)`, the one resolver behind every skattekonto reader: 2012 for an enskild
  firma whose company_settings.skattekonto_account is 2012, else 1630."""
  return (await session.execute(_RESOLVED, {"c": company_id})).scalar_one()


async def derive_skattekonto_account(session: AsyncSession, company_id: UUID | str) -> str | None:
  """`derive_skattekonto_account(p_company_id)`: which account the books use. 1630 when any posted or reversed line is on
  1630, else 2012 when one is on 2012, else None. Evidence only; company_skattekonto_account is the resolver."""
  return (await session.execute(_DERIVED, {"c": company_id})).scalar_one()


async def skattekonto_shape_accounts(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """`skattekonto_shape_accounts(p_company_id)`: the accounts the VAT functions treat as the skattekonto when they
  recognise a pure 26xx movement against it: 1630, plus 2012 for an enskild firma, by legal form and not by the setting,
  so a firm that switches account keeps its declared history."""
  return ["1630", "2012"] if (await session.execute(_IS_ENSKILD_FIRMA, {"c": company_id})).scalar_one() else ["1630"]
