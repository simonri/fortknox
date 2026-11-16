"""Ledger account services. Stubs for the parts other modules need before ledger is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


def get_bas_reference(account_number: str) -> dict[str, Any] | None:
  """The BAS 2026 reference account (`{account_number, account_name, account_class, ...}`), or None."""
  raise PortStub("src/lib/bookkeeping/bas-reference.ts:getBASReference")


async def seed_chart_of_accounts(session: Any, company_id: Any, entity_type: str) -> None:
  """The `seed_chart_of_accounts(p_company_id, p_entity_type)` function (db_objects: ledger, python_service): seed
  the company's BAS chart of accounts for its legal form."""
  raise PortStub("function:seed_chart_of_accounts")


def resolve_sek_amount_or_null(amount: Any, amount_sek: Any, currency: str | None, exchange_rate: Any) -> Any:
  """src/lib/bookkeeping/currency-utils.ts resolveSekAmountOrNull: the amount itself for SEK (or no currency), else the
  stored SEK amount öre-rounded, else amount * exchange_rate öre-rounded (a positive rate), else None."""
  raise PortStub("src/lib/bookkeeping/currency-utils.ts:resolveSekAmountOrNull")


def resolve_sek_amount(amount: Any, amount_sek: Any, currency: str | None, exchange_rate: Any) -> Any:
  """src/lib/bookkeeping/currency-utils.ts resolveSekAmount: resolveSekAmountOrNull, falling back to the amount itself.
  Stub (PLAN 4.10) for bookkeeping.api.02's accruals_from_invoices (port/ledger has it in api.currency.currency_utils)."""
  raise PortStub("src/lib/bookkeeping/currency-utils.ts:resolveSekAmount")


def build_currency_metadata(currency: str | None, amount_in_currency: Any, exchange_rate: Any) -> dict[str, Any]:
  """src/lib/bookkeeping/currency-utils.ts buildCurrencyMetadata: {} for SEK (or no currency), else the line's
  {currency, amount_in_currency (when not null), exchange_rate (when a positive rate)}. Stub (PLAN 4.10) for
  bookkeeping.api.04's early port of buildTransactionEntryLines (port/ledger has it in api.currency.currency_utils)."""
  raise PortStub("src/lib/bookkeeping/currency-utils.ts:buildCurrencyMetadata")
