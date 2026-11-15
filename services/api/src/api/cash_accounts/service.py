"""Cash account services. Stubs for the parts other modules need before banking is ported (PLAN 4.10)."""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


def resolve_account(cash_accounts: Sequence[Any], cash_account_id: str | None, currency: str) -> dict[str, Any]:
  """The BAS ledger account for a bank transaction: `{"account": "<number>", "fallback": bool}`."""
  raise PortStub("src/lib/cash-accounts/resolve-account.ts:resolveAccount")


async def promote_psd2_cash_account(session: AsyncSession, company_id: UUID, payload: dict[str, Any]) -> dict[str, Any]:
  """The `promote_psd2_cash_account(p_company_id, p_payload)` RPC (db_objects: banking, python_service; called by
  src/lib/cash-accounts/service.ts): binds a PSD2 provider account (bank_connection_id, external_uid,
  expected_session_id, currency, ledger_account, iban, enabled, reuse_cash_account_id) to a cash account, merging its
  twins."""
  raise PortStub("function:promote_psd2_cash_account")


async def plan_cash_account_twins(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """The `plan_cash_account_twins(p_company_id)` RPC (db_objects: banking, python_service; called by
  src/lib/cash-accounts/heal-twins.ts): the twin groups a heal would merge, `{groups: [...]}`."""
  raise PortStub("function:plan_cash_account_twins")
