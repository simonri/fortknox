"""The customer record (port of src/lib/customers/customer-record.ts), defined once for every door that reads one
customer: v1 GET /customers/{id} (and the PATCH and DELETE responses) and the MCP drill-in gnubok_get_customer
(crm#1061).
"""

from dataclasses import replace
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.customers.protect_personal_number import mask_customer_row
from api.invoices.send_order import SendOrderWay
from api.parties.rows import json_rows, select_rows


class CustomerRecordSchema(BaseModel):
  id: UUID
  name: str
  customer_type: str
  customer_number: str | None
  contact_person: str | None
  email: str | None
  phone: str | None
  invoice_email_cc_addresses: list[str] | None
  invoice_email_bcc_addresses: list[str] | None
  address_line1: str | None
  address_line2: str | None
  postal_code: str | None
  city: str | None
  address_state: str | None
  """State or province of a US or Canadian address ('WA')."""
  country: str
  org_number: str | None
  vat_number: str | None
  vat_number_validated: bool
  personal_number: str | None
  """Always the masked display form ('********-1234'), never the stored value."""
  language: Literal["sv", "en"]
  """Language of the customer's invoice PDF and email."""
  default_payment_terms: int
  invoice_reference: str | None
  """Fakturareferens: the Er referens a new invoice to this customer gets when the request states none."""
  invoice_marking: str | None
  """Märkning: the invoice_marking a new invoice to this customer gets when the request states none."""
  invoice_send_way: SendOrderWay | None
  """Skickas som: the way this customer's invoices go out first; null follows the company's invoice_send_order."""
  notes: str | None
  party_id: UUID | None
  """The party (motpart) behind the customer: one per counterpart, shared with the supplier side and the ledger. Null for
  private individuals."""
  archived_at: str | None
  created_at: str
  updated_at: str


# Never SELECT *: user_id and company_id (internal scoping) and vat_number_validated_at (internal timestamp) stay out.
CUSTOMER_RECORD_KEYS: tuple[str, ...] = tuple(CustomerRecordSchema.model_fields)
CUSTOMER_RECORD_COLUMNS = ", ".join(CUSTOMER_RECORD_KEYS)


async def read_customer_record(session: AsyncSession, company_id: UUID | str, customer_id: UUID | str) -> tuple[dict[str, Any] | None, DBAPIError | None]:
  """`(data, error)`: one customer of the company, personnummer masked, or None when no customer with that id exists in
  it. The error is the database's, for the door to translate into its own envelope."""
  found = await select_rows(session, "customers", {"company_id": company_id, "id": customer_id}, columns=CUSTOMER_RECORD_COLUMNS)
  if found.error is not None:
    return None, found.error
  rows = json_rows(found)
  return (mask_customer_row(rows[0]) if rows else None), None


def to_customer_record(row: dict[str, Any]) -> dict[str, Any]:
  """A row the customer commands answered (api.customers.commands), already masked, cut to the record's fields: what
  every v1 customer write returns. A field the row lacks (a dry run has no id or timestamps) is None."""
  return {key: row.get(key) for key in CUSTOMER_RECORD_KEYS}


def customer_record_outcome(outcome: OperationOutcome) -> OperationOutcome:
  """A customer command's outcome with its row (or dry-run preview) cut to the record."""
  if not outcome.ok:
    return outcome
  if outcome.dry_run:
    preview = to_customer_record(outcome.preview)
    if "changes" in outcome.preview:
      preview["changes"] = outcome.preview["changes"]
    return replace(outcome, preview=preview)
  return replace(outcome, data=to_customer_record(outcome.data))
