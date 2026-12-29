"""Finish a migrated sales-invoice register: what to write for one stored invoice and its hydrated detail form, or why to
leave it alone (port of src/extensions/general/arcim-migration/lib/complete-invoice-lines.ts).

Fortnox, Briox and Björn Lundén ship no rows in a list response, so an invoice the migration's hydration budget did not
reach is a header with a total and no invoice_items. The hourly pass (invoice-completion-worker.ts) finds those, and this
planner decides per invoice:
- the rows, for an invoice that has none;
- the header VAT split, when the stored one is the "unknown" shape the old import left behind.
Never the total, the status, the customer, payments or any journal entry: every report reads the ledger, so nothing that was
filed changes. Both go through api.invoices.complete_invoice_rows, one transaction and one behandlingshistorik event each."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, TypedDict

import structlog

from api.currency.currency_utils import is_kronor_currency, sek_of_foreign
from api.invoices.complete_invoice_rows import InvoiceHeaderVatSplit
from api.migration_providers.entity_mapper import map_sales_invoice, rows_contradict_header, rows_total
from api.money import Number, equal_ore, round_ore

log = structlog.get_logger("extensions/arcim-migration/complete-invoice-lines")

COMPLETE_INVOICE_LINES_SOURCE: Final = "complete-invoice-lines"
"""The writer named in the trail; also the default actor id (the hourly cron)."""


class CandidateRow(TypedDict):
  id: str
  user_id: str
  customer_id: str
  invoice_number: str | None
  invoice_date: str
  total: Number
  subtotal: Number | None
  vat_amount: Number | None
  vat_rate: Number | None
  vat_treatment: str | None
  currency: str | None
  exchange_rate: Number | None


@dataclass(frozen=True, slots=True)
class PlannedWrite:
  row: CandidateRow
  items: list[dict[str, Any]]
  """The invoice_items columns per row; the RPC stamps invoice_id itself."""
  header: InvoiceHeaderVatSplit | None
  """The header VAT split the detail form established, as the RPC's p_header."""
  vat_unresolved: bool


@dataclass(frozen=True, slots=True)
class LeftAlone:
  reason: Literal["noLinesAtProvider", "totalMismatch", "rowsMismatch"]


def _header_holds_no_vat_evidence(row: CandidateRow) -> bool:
  """A null rate is "the source did not say"; a non-zero rate beside 0 kr of VAT and subtotal = total is what the old
  mapper wrote for every Fortnox invoice, a contradiction. A split consistent with itself, momsfri included, is evidence."""
  if row["vat_rate"] is None:
    return True
  if row["vat_rate"] == 0:
    return False
  subtotal = row["subtotal"] if row["subtotal"] is not None else row["total"]
  return equal_ore(row["vat_amount"] if row["vat_amount"] is not None else 0, 0) and equal_ore(subtotal, row["total"])


def _to_row_sek(amount: Number, row: CandidateRow) -> Number | None:
  if is_kronor_currency(row["currency"]):
    return round_ore(amount)
  return sek_of_foreign(amount, row["exchange_rate"]) if row["exchange_rate"] is not None else None


def plan_invoice_line_completion(row: CandidateRow, dto: Mapping[str, Any], company_id: str) -> PlannedWrite | LeftAlone:
  """planInvoiceLineCompletion."""
  if not dto["lines"]:
    return LeftAlone("noLinesAtProvider")
  # The placeholder 0 of a total the provider did not state agrees with no stored total; the import refuses it too.
  if dto.get("totalUnresolved"):
    return LeftAlone("totalMismatch")

  # The mapper the migration used, so these rows are indistinguishable from a fully hydrated import's. No exchange-rate
  # index: the SEK twins come from the rate the row already carries.
  mapped = map_sales_invoice(dto, row["user_id"], company_id, row["customer_id"])
  invoice = mapped.invoice
  if not equal_ore(invoice["total"], row["total"]):
    log.warning(
      "detail total differs from the stored total; invoice left untouched",
      companyId=company_id,
      invoiceId=row["id"],
      invoiceNumber=row["invoice_number"],
      stored=row["total"],
      provider=invoice["total"],
    )
    return LeftAlone("totalMismatch")
  if mapped.vat_unresolved:
    return PlannedWrite(row=row, items=mapped.items, header=None, vat_unresolved=True)

  subtotal, vat_amount = invoice["subtotal"], invoice["vat_amount"]
  # Rows that contradict their own header are worse than no rows.
  if rows_contradict_header(mapped.items, subtotal, vat_amount):
    log.warning(
      "mapped rows do not add up to the header; invoice left untouched",
      companyId=company_id,
      invoiceId=row["id"],
      invoiceNumber=row["invoice_number"],
      headerNet=subtotal,
      rowsNet=round_ore(rows_total(mapped.items, "line_total")),
      headerVat=vat_amount,
      rowsVat=round_ore(rows_total(mapped.items, "vat_amount")),
      rows=len(mapped.items),
    )
    return LeftAlone("rowsMismatch")

  header: InvoiceHeaderVatSplit | None = None
  if _header_holds_no_vat_evidence(row):
    header = {
      "subtotal": subtotal,
      "subtotal_sek": _to_row_sek(subtotal, row),
      "vat_amount": vat_amount,
      "vat_amount_sek": _to_row_sek(vat_amount, row),
      "vat_rate": invoice["vat_rate"],
      "vat_treatment": invoice["vat_treatment"],
    }
  return PlannedWrite(row=row, items=mapped.items, header=header, vat_unresolved=False)
