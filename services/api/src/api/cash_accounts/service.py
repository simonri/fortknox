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


async def heal_cash_account_twins(
  session: AsyncSession, company_id: UUID, expected_fingerprint: str, operation_id: UUID, actor: dict[str, Any]
) -> dict[str, Any]:
  """The `heal_cash_account_twins(p_company_id, p_expected_fingerprint, p_operation_id, p_actor)` RPC (db_objects:
  banking, python_service; called by src/lib/cash-accounts/heal-twins.ts) with its helpers capture_cash_twin_expected_state,
  check_cash_twin_expected_state and cash_repair_state_hash (db_objects platform, python_service; helpers move with the
  RPC, PLAN 4.1 step 5): merges the twin groups plan_cash_account_twins reports, refusing when the fingerprint no
  longer matches."""
  raise PortStub("function:heal_cash_account_twins")


async def verify_cash_account_twin_repair(session: AsyncSession, company_id: UUID, operation_id: UUID) -> dict[str, Any]:
  """The `verify_cash_account_twin_repair(p_company_id, p_operation_id)` RPC (db_objects: banking, python_service): checks
  a finished heal against its captured expected state (check_cash_twin_expected_state, cash_repair_state_hash,
  inspect_cash_account_routing)."""
  raise PortStub("function:verify_cash_account_twin_repair")


async def propagate_legacy_payee_write(session: AsyncSession, company_id: UUID, changes: dict[str, Any]) -> None:
  """Write a settings body's legacy payment-instruction fields (bank_name ... bic, invoice_payment_accounts) through
  to the default payee cash account per currency (migration 20260904010000). Raises on failure."""
  raise PortStub("src/lib/cash-accounts/invoice-payee.ts:propagateLegacyPayeeWrite")


async def list_for_company(session: AsyncSession, company_id: str, opts: dict[str, Any] | None = None) -> list[dict[str, Any]]:
  """The company's cash_accounts rows sorted `is_primary DESC, ledger_account ASC`; `{"enabledOnly": True}` keeps the
  enabled ones."""
  raise PortStub("src/lib/cash-accounts/service.ts:listForCompany")


async def find_pairable_cash_account_by_iban(
  session: AsyncSession, company_id: UUID | str, iban: str, opts: dict[str, Any] | None = None
) -> dict[str, Any] | None:
  """src/lib/cash-accounts/service.ts findPairableCashAccountByIban: the one enabled, non-orphaned cash account an
  own-account transfer may pair with by (normalized) IBAN; `{"excludeCashAccountId": id}` names the transaction's own
  account (its same-currency rows on that IBAN never pair). None when nothing, or more than one candidate, survives.
  Stub (PLAN 4.10) for bookkeeping.api.06's own-account detector."""
  raise PortStub("src/lib/cash-accounts/service.ts:findPairableCashAccountByIban")


def primary_ineligible_reason(account: Any) -> str | None:
  """src/lib/cash-accounts/primary.ts primaryIneligibleReason: why `account` ({enabled, currency, ledger_account})
  cannot be the company's primary, in check order: 'disabled', 'not_sek' (currency upper-cased, None read as ''),
  'not_bank_account' (not BAS 19[2-9]x); None when it can. Stub (PLAN 4.10) for bookkeeping.api.07's
  resolvePrimaryBankAccount."""
  raise PortStub("src/lib/cash-accounts/primary.ts:primaryIneligibleReason")


async def get_primary(session: AsyncSession, company_id: str, currency: str | None = None) -> dict[str, Any] | None:
  """The primary cash account, optionally for one currency, falling back to the global primary."""
  raise PortStub("src/lib/cash-accounts/service.ts:getPrimary")


def normalize_iban(iban: str | None) -> str | None:
  """src/lib/cash-accounts/ledger-slots.ts normalizeIban (re-exported by service.ts): whitespace removed, upper-cased;
  None for an empty result. Stub (PLAN 4.10) for reconciliation.api.01's bank/unmatched-entries."""
  raise PortStub("src/lib/cash-accounts/ledger-slots.ts:normalizeIban")


async def describe_cash_account_siblings(session: AsyncSession, company_id: UUID | str, cash_account_id: str) -> dict[str, Any] | None:
  """src/lib/cash-accounts/service.ts describeCashAccountSiblings: `{own, siblings}` of SiblingCashAccount `{id,
  ledger_account, currency, live, released}`: the row itself and the other enabled rows on the same normalized IBAN in
  the same currency on another ledger (#1643). None when the row is missing or a lookup fails; no siblings without an
  IBAN. Stub (PLAN 4.10) for reconciliation.api.01's manualLink and bank/unmatched-entries."""
  raise PortStub("src/lib/cash-accounts/service.ts:describeCashAccountSiblings")


def should_repoint_to_sibling(described: dict[str, Any], sibling: dict[str, Any]) -> bool:
  """src/lib/cash-accounts/service.ts shouldRepointToSibling: a live sibling always; otherwise only when the row's own
  holder is released and no sibling is live. Stub (PLAN 4.10) for reconciliation.api.01."""
  raise PortStub("src/lib/cash-accounts/service.ts:shouldRepointToSibling")
