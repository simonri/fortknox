"""Add the BAS accounts our own webshop prefill needs to the company's chart (src/lib/webshop-orders/ensure-accounts.ts,
ported early by webshops.api.01), so booking an order does not fail on AccountsNotInChartError for an account the user
never chose.

Deliberately narrow: only a closed set is ever created, and only when a submitted line uses one, so a typo still surfaces
as a real error. A soft-deleted (is_active = false) row is reactivated: the engine treats inactive exactly like missing.
Non-fatal by design: if this cannot write, booking proceeds and the engine raises its normal typed error.
"""

from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import attempt, db_message
from api.logging import Logger
from api.webshop_orders.booking_lines import WEBSHOP_PREFILL_ACCOUNTS
from api.webshop_orders.country_routing import COUNTRY_PRESET_ACCOUNTS, OSS_REVENUE_ACCOUNT


async def ensure_webshop_prefill_accounts(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, account_numbers: Iterable[str], log: Logger
) -> None:
  """ensureWebshopPrefillAccounts: the accounts the Swedish prefill can emit."""
  await _ensure_bas_accounts(session, company_id, user_id, [n for n in account_numbers if n in WEBSHOP_PREFILL_ACCOUNTS], log)


async def ensure_country_preset_accounts(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, account_numbers: Iterable[str], log: Logger
) -> None:
  """ensureCountryPresetAccounts: the accounts the country presets name (3106, 2670, 3105) and the services accounts an
  order with nothing to ship books instead of a goods account (3305, 3308), run when a store saves rules that use them.
  3106 is created with VAT code OSS, so the momsdeklaration keeps it out of every ruta."""
  await _ensure_bas_accounts(session, company_id, user_id, [n for n in account_numbers if n in COUNTRY_PRESET_ACCOUNTS], log)


async def _ensure_bas_accounts(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, account_numbers: Sequence[str], log: Logger) -> None:
  wanted = list(dict.fromkeys(account_numbers))
  if not wanted:
    return
  scope: dict[str, Any] = {"c": str(company_id)}
  existing = await attempt(
    session,
    "SELECT id, account_number, is_active FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(:wanted)",
    scope | {"wanted": wanted},
  )
  if existing.error is not None:
    log.warning("webshop chart lookup failed; booking continues", error=db_message(existing.error))
    return

  inactive = [str(r["id"]) for r in existing.rows if not r["is_active"]]
  if inactive:
    reactivated = await attempt(
      session,
      "UPDATE chart_of_accounts SET is_active = true WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)",
      scope | {"ids": inactive},
    )
    if reactivated.error is not None:
      log.warning("webshop chart reactivate failed; booking continues", error=db_message(reactivated.error))

  present = {r["account_number"] for r in existing.rows}
  for account_number in wanted:
    if account_number in present:
      continue
    bas = get_bas_reference(account_number)
    if bas is None:
      # Every account in both closed sets is a real BAS account: a miss means the reference data drifted.
      log.warning("no BAS reference for webshop prefill account", accountNumber=account_number)
      continue
    # Concurrent bookings of two orders race here; the loser's insert is a no-op instead of a 23505.
    inserted = await attempt(
      session,
      """
      INSERT INTO chart_of_accounts
        (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, sru_code,
         k2_excluded, default_vat_treatment, plan_type, is_active, is_system_account)
      VALUES (CAST(:u AS uuid), CAST(:c AS uuid), :account_number, :account_name, :account_class, :account_group, :account_type,
              :normal_balance, :sru_code, :k2_excluded, :default_vat_treatment, 'full_bas', true, false)
      ON CONFLICT (company_id, account_number) DO NOTHING
      """,
      scope
      | {
        "u": str(user_id),
        "account_number": account_number,
        "account_name": bas["account_name"],
        "account_class": bas["account_class"],
        "account_group": bas["account_group"],
        "account_type": bas["account_type"],
        "normal_balance": bas["normal_balance"],
        "sru_code": bas.get("sru_code"),
        "k2_excluded": bas.get("k2_excluded") or False,
        "default_vat_treatment": "oss" if account_number == OSS_REVENUE_ACCOUNT else None,
      },
    )
    if inserted.error is not None:
      log.warning("webshop chart insert failed; booking continues", accountNumber=account_number, error=db_message(inserted.error))
