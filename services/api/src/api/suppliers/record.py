"""The supplier record (port of src/lib/suppliers/supplier-record.ts), defined once for every door that reads one
supplier: v1 GET /suppliers/{id} (and the PATCH and DELETE responses) and the MCP drill-in gnubok_get_supplier
(crm#1061).
"""

from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.parties.rows import json_rows, select_rows


class SupplierRecordSchema(BaseModel):
  id: UUID
  name: str
  supplier_type: str
  email: str | None
  phone: str | None
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  country: str
  org_number: str | None
  vat_number: str | None
  bankgiro: str | None
  plusgiro: str | None
  bank_account: str | None
  iban: str | None
  bic: str | None
  clearing_number: str | None
  """Swedish bank account: clearing number and account number, as supplied."""
  account_number: str | None
  default_expense_account: str | None
  default_payment_terms: int
  default_currency: str
  self_billing_agreement_ref: str | None
  """The self-billing agreement with the supplier (ML 2023:200 17 kap 15 §), printed on a självfaktura to it; null = none
  (crm#1367)."""
  auto_debit: bool
  """The supplier debits its invoices itself (autogiro, account debit): they stay out of to-pay lists and payments
  (crm#1463)."""
  default_dimensions: dict[str, str]
  """Dimension bag {sie_dim_no: code} its new supplier invoices take when they name none (accounted#144)."""
  notes: str | None
  party_id: UUID | None
  """The party (motpart) behind the supplier: one per counterpart, shared with the customer side and the ledger."""
  archived_at: str | None
  created_at: str
  updated_at: str


# Never SELECT *: user_id and company_id stay out.
SUPPLIER_RECORD_KEYS: tuple[str, ...] = tuple(SupplierRecordSchema.model_fields)
SUPPLIER_RECORD_COLUMNS = ", ".join(SUPPLIER_RECORD_KEYS)


async def read_supplier_record(session: AsyncSession, company_id: UUID | str, supplier_id: UUID | str) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """`(data, error)`: one supplier of the company, or None when no supplier with that id exists in it. The error is the
  database's, for the door to translate into its own envelope."""
  found = await select_rows(session, "suppliers", {"company_id": company_id, "id": supplier_id}, columns=SUPPLIER_RECORD_COLUMNS)
  if found.error is not None:
    return None, found.error
  rows = json_rows(found)
  return (rows[0] if rows else None), None
