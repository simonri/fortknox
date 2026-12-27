"""The rows of Accounted's reskontra tests written into the database, where the TS read them through a JS twin of the RPC
(tests/reskontra-rpc-port.ts). Rows name each other ("inv-1"); ref() is the id a name is stored under."""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid5

from api.tests.reports.conftest import REQUIRED, Books

_REFERENCES = {
  "id",
  "customer_id",
  "invoice_id",
  "journal_entry_id",
  "credited_invoice_id",
  "request_id",
  "settlement_journal_entry_id",
  "reverses_id",
  "supplier_id",
  "supplier_invoice_id",
}
_NAMESPACE = UUID("7e5c0000-0000-4000-8000-000000000000")
_DEFAULTS: dict[str, dict[str, Any]] = {
  "invoices": {"vat_treatment": "standard_25", "vat_rate": 25, "document_type": "invoice", "invoice_date": "2026-01-01", "currency": "SEK"},
  "invoice_payments": {"currency": "SEK"},
  "invoice_write_offs": {**REQUIRED["invoice_write_offs"], "amount": 1, "net_amount": 1},
  "rot_rut_payout_requests": {"deduction_type": "rut", "name": "Begäran", "requested_total": 3000, "file_name": "begaran.xml"},
  "rot_rut_payout_request_items": {"requested_amount": 3000},
  "supplier_invoices": {
    **REQUIRED["supplier_invoices"],
    "supplier_id": "sup-1",
    "invoice_date": "2026-01-01",
    "due_date": "2026-06-01",
    "status": "approved",
    "currency": "SEK",
    "paid_amount": 0,
  },
  "supplier_invoice_payments": {"currency": "SEK"},
  "journal_entries": {"source_type": "rot_rut_payout", "voucher_series": "A", "voucher_number": 900, "description": "Utbetalning"},
}


def ref(name: str) -> str:
  return str(uuid5(_NAMESPACE, name))


async def write_rows(books: Books, tables: dict[str, list[dict[str, Any]]]) -> None:
  for name, title in {row["customer_id"]: row.pop("customer_name", None) for row in map(dict, tables.get("invoices", [])) if row.get("customer_id")}.items():
    if title:
      await books.insert("customers", id=ref(name), name=title, customer_type="swedish_business")
  for name, title in {row["supplier_id"]: row["supplier_name"] for row in tables.get("supplier_invoices", []) if row.get("supplier_name")}.items():
    await books.insert("suppliers", id=ref(name), name=title, supplier_type="swedish_business")
  for table, rows in tables.items():
    defaults = _DEFAULTS[table] | ({"fiscal_period_id": books.period_id} if table == "journal_entries" else {})
    for number, given in enumerate(rows):
      row = {**defaults, **given}
      row.pop("customer_name", None)
      row.pop("supplier_name", None)
      if table == "supplier_invoices":
        row.setdefault("id", f"{table}-{number}")
        row.setdefault("supplier_invoice_number", f"L-{number}")
        row.setdefault("arrival_number", number + 1)
        row.setdefault("remaining_amount", row["total"] - row["paid_amount"])
      if table == "invoices":
        row.setdefault("subtotal", row["total"])
        row.setdefault("id", f"{table}-{number}")
        row.setdefault("invoice_number", f"NR-{number}")
      if table == "invoice_write_offs":
        row["journal_entry_id"] = f"je-{row['id']}"
      await books.insert(table, **{key: _stored(key, value) for key, value in row.items()})


def _stored(key: str, value: Any) -> Any:
  if key in _REFERENCES and value is not None:
    return ref(value)
  return Decimal(str(value)) if isinstance(value, float) else value


def payout(status: str, decided: int, day: str) -> dict[str, list[dict[str, Any]]]:
  """One begäran item for inv-rut, on a begäran settled by the payout verifikat of `day`."""
  return {
    "rot_rut_payout_requests": [{"id": "req", "status": status, "settlement_journal_entry_id": "je-payout"}],
    "rot_rut_payout_request_items": [{"id": "item", "invoice_id": "inv-rut", "request_id": "req", "decided_amount": decided}],
    "journal_entries": [{"id": "je-payout", "entry_date": day, "status": "posted"}],
  }
