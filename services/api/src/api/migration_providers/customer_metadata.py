"""Fill what a provider register knows and a matched card lacks (port of
src/extensions/general/arcim-migration/lib/customer-metadata.ts).

`existing` holds the columns the caller read. A column it left out is never filled, and NULL is the only "never
configured" value: an empty string or list is an explicit clear, so a rerun of the migration leaves it alone."""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.common.zod import js_trim

_ADDRESS_COLUMNS: Final = ("address_line1", "address_line2", "postal_code", "city")
_SINGLE_COLUMNS: Final = ("email", "phone", "country", "vat_number", "notes")
_SUPPLIER_COLUMNS: Final = ("org_number", "bankgiro", "plusgiro", "iban", "bic", "default_expense_account")
_BANK_ACCOUNT_COLUMNS: Final = ("clearing_number", "account_number")
_CUSTOMER_WRITE_COLUMNS: Final = (
  "contact_person",
  "invoice_email_cc_addresses",
  "invoice_email_bcc_addresses",
  "org_number",
  "customer_number",
  *_ADDRESS_COLUMNS,
  *_SINGLE_COLUMNS,
)
_SUPPLIER_WRITE_COLUMNS: Final = (*_ADDRESS_COLUMNS, *_SINGLE_COLUMNS, *_SUPPLIER_COLUMNS, *_BANK_ACCOUNT_COLUMNS)


def _provider_text(value: Any) -> str | None:
  """A real provider value: an empty or blank string is no value."""
  return value if isinstance(value, str) and js_trim(value) else None


def _email_list(value: Any) -> list[str] | None:
  return value if isinstance(value, list) and value and all(isinstance(x, str) for x in value) else None


def _never_set(existing: Mapping[str, Any], column: str) -> bool:
  return column in existing and existing[column] is None


def _party_details(existing: Mapping[str, Any], mapped: Mapping[str, Any]) -> dict[str, Any]:
  """The contact columns a matched card is missing (crm#1436). The postal address is one block, filled only on a card
  with no part of one, so a city the user typed is never paired with the provider's street."""
  changes = _filled(existing, mapped, _SINGLE_COLUMNS)
  if all(_never_set(existing, column) for column in _ADDRESS_COLUMNS):
    changes |= _filled(existing, mapped, _ADDRESS_COLUMNS)
  return changes


def _filled(existing: Mapping[str, Any], mapped: Mapping[str, Any], columns: Sequence[str]) -> dict[str, Any]:
  return {column: value for column in columns if _never_set(existing, column) and (value := _provider_text(mapped.get(column))) is not None}


def build_customer_metadata_enrichment(existing: Mapping[str, Any], mapped: Mapping[str, Any]) -> dict[str, Any] | None:
  """buildCustomerMetadataEnrichment: the customer columns to write, or None. An individual never learns an org number
  from a record matched by name: it has none, and its personnummer lives encrypted in personal_number."""
  changes = _party_details(existing, mapped) | _filled(existing, mapped, ("contact_person", "customer_number"))
  if existing.get("customer_type") != "individual":
    changes |= _filled(existing, mapped, ("org_number",))
  for column in ("invoice_email_cc_addresses", "invoice_email_bcc_addresses"):
    addresses = _email_list(mapped.get(column))
    if _never_set(existing, column) and addresses is not None:
      changes[column] = addresses
  return changes or None


def _digits(value: Any) -> str:
  return re.sub(r"\D", "", value, flags=re.ASCII) if isinstance(value, str) else ""


def build_supplier_enrichment(existing: Mapping[str, Any], mapped: Mapping[str, Any]) -> dict[str, Any] | None:
  """buildSupplierEnrichment: the supplier twin. The bank account is one block, filled only on a card with neither a
  clearing nor an account number. A card whose free-text bank_account holds the same account (an earlier import wrote it,
  without its clearing number) gets the block too; one the user wrote another account into keeps it."""
  changes = _party_details(existing, mapped) | _filled(existing, mapped, _SUPPLIER_COLUMNS)
  clearing, account = _provider_text(mapped.get("clearing_number")), _provider_text(mapped.get("account_number"))
  legacy = _digits(existing.get("bank_account"))
  if (
    account is not None
    and all(_never_set(existing, column) for column in _BANK_ACCOUNT_COLUMNS)
    and (not legacy or legacy in (_digits(account), _digits(f"{clearing or ''}{account}")))
  ):
    changes["account_number"] = account
    if clearing is not None:
      changes["clearing_number"] = clearing
  return changes or None


async def _write(
  session: AsyncSession, table: str, columns: Sequence[str], company_id: str, card_id: str, changes: Mapping[str, Any]
) -> DbResult:
  written = [column for column in columns if column in changes]
  guarded = dict.fromkeys(written)
  if any(column in changes for column in _ADDRESS_COLUMNS):
    guarded |= dict.fromkeys(_ADDRESS_COLUMNS)
  if "account_number" in changes:
    guarded |= dict.fromkeys(_BANK_ACCOUNT_COLUMNS)
  return await attempt(
    session,
    f"""UPDATE {table} SET {", ".join(f"{column} = :{column}" for column in written)}
         WHERE id = CAST(:card_id AS uuid) AND company_id = CAST(:company_id AS uuid) AND {" AND ".join(f"{column} IS NULL" for column in guarded)}
     RETURNING id""",
    {**{column: changes[column] for column in written}, "card_id": card_id, "company_id": company_id},
  )


async def write_customer_enrichment(session: AsyncSession, company_id: str, customer_id: str, changes: Mapping[str, Any]) -> DbResult:
  """writeCustomerEnrichment. Every column it fills must still be NULL at the write, or nothing is written: a value the
  user typed after the card was read stays. No row when the card changed in between."""
  return await _write(session, "customers", _CUSTOMER_WRITE_COLUMNS, company_id, customer_id, changes)


async def write_supplier_enrichment(session: AsyncSession, company_id: str, supplier_id: str, changes: Mapping[str, Any]) -> DbResult:
  """writeSupplierEnrichment, the supplier twin of write_customer_enrichment."""
  return await _write(session, "suppliers", _SUPPLIER_WRITE_COLUMNS, company_id, supplier_id, changes)
