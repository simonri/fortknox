"""Which ledger account a company runs its skattekonto on, derived from its books (src/lib/skatteverket/skattekonto-account.ts;
resolve_skattekonto_account and the template helpers are in api.skatteverket.service)."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.entity_type import legal_form_profile, resolve_company_entity_type
from api.companies.service import EntityType
from api.skatteverket.service import SKATTEKONTO_ACCOUNT_DEFAULT, resolve_skattekonto_account
from api.skatteverket.token_store import written

SKATTEKONTO_ACCOUNT_EQUITY = "2012"


def skattekonto_account_choices(entity_type: EntityType) -> list[str]:
  """The accounts a company of this form may run its skattekonto on, the default first."""
  accounts = legal_form_profile(entity_type).bookkeeping.skattekonto_accounts
  return [account for account in accounts if account in (SKATTEKONTO_ACCOUNT_DEFAULT, SKATTEKONTO_ACCOUNT_EQUITY)]


async def derive_skattekonto_account_from_books(session: AsyncSession, company_id: UUID | str) -> str | None:
  """What the books say: 1630 when any posted line is on 1630, else 2012 when one is on 2012, else None. The SQL function
  derive_skattekonto_account()."""
  try:
    async with session.begin_nested():
      return (
        await session.execute(
          text("""
            SELECT min(l.account_number) FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
             WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number IN ('1630', '2012')
          """),
          {"c": company_id},
        )
      ).scalar_one()
  except Exception as e:
    raise RuntimeError(f"Kunde inte läsa bokföringen på skattekontot: {e}") from e


async def ensure_skattekonto_account_derived(session: AsyncSession, company_id: UUID | str, on_error: Callable[[Exception], Any]) -> str | None:
  """Derive the choice once, when a company's skattekonto rows first arrive and it has not chosen: an enskild firma whose books run
  2012 and never 1630 (an imported K1 or Fortnox chart) gets 2012 stored. Stored only on evidence, and a stored value is never
  changed. Best effort, never raises. Answers the account the company resolves to afterwards, None when that cannot be read."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text("SELECT entity_type, skattekonto_account FROM company_settings WHERE company_id = :c"), {"c": company_id})).first()
      unset = row is not None and row.skattekonto_account is None
      choices = skattekonto_account_choices(await resolve_company_entity_type(session, company_id, row.entity_type)) if row and unset else []
    if SKATTEKONTO_ACCOUNT_EQUITY in choices:
      derived = await derive_skattekonto_account_from_books(session, company_id)
      if derived:

        async def store() -> None:
          await session.execute(
            text("UPDATE company_settings SET skattekonto_account = :a WHERE company_id = :c AND skattekonto_account IS NULL"),
            {"a": derived, "c": company_id},
          )

        await written(session, store)
  except Exception as err:
    on_error(err)
  try:
    return await resolve_skattekonto_account(session, company_id)
  except Exception as err:
    on_error(err)
    return None
