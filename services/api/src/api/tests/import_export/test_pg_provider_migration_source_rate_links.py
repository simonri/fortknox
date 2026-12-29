"""Port of tests/pg/provider-migration-source-rate-links.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-source-rate-links.sql (crm#1039): a migrated foreign-currency invoice takes the SEK amount
its verifikat books, and only once the follow-up has linked it.

Dropped: the script's two has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.migration_providers import service as migration
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Line, insert_fiscal_period, post
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# What a source-rate link may change on the invoice row; everything else stays.
RATED = {
  "journal_entry_id",
  "registration_journal_entry_id",
  "exchange_rate",
  "exchange_rate_date",
  "total_sek",
  "subtotal_sek",
  "vat_amount_sek",
  "updated_at",
}
# Imported at our own rate: 1 000 EUR at 11.20 is 11 200.00 kr, while the verifikat books 11 234.50 kr at the source's 11.2345.
EUR = {
  "document_type": "invoice",
  "invoice_date": "2026-05-04",
  "due_date": "2026-06-03",
  "currency": "EUR",
  "exchange_rate": 11.2,
  "exchange_rate_date": "2026-05-03",
  "subtotal": 1000,
  "subtotal_sek": 11200,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 1000,
  "total_sek": 11200,
  "vat_treatment": "export",
  "vat_rate": 0,
  "status": "sent",
}
SEK = {
  "currency": "SEK",
  "exchange_rate": None,
  "exchange_rate_date": None,
  "subtotal": 100,
  "subtotal_sek": 100,
  "vat_amount": 25,
  "vat_amount_sek": 25,
  "total": 125,
  "total_sek": 125,
  "vat_treatment": "standard_25",
  "vat_rate": 25,
}


def item(amount: int, vat_rate: float = 0, vat_amount: int = 0, **more: Any) -> dict[str, Any]:
  return {
    "sort_order": 1,
    "description": "Work",
    "quantity": 1,
    "unit_price": amount,
    "line_total": amount,
    "vat_rate": vat_rate,
    "vat_amount": vat_amount,
    **more,
  }


def link(kind: str, day: str, total_sek: int, currency: str, number: int) -> dict[str, Any]:
  return {"kind": kind, "invoiceDate": day, "totalSek": total_sek, "currencyCode": currency, "sourceVoucher": {"series": "B", "number": number}}


def sale(number: str, source: dict[str, Any], line: dict[str, Any], **header: Any) -> dict[str, Any]:
  row = {**EUR, "invoice_number": number, **header}
  return {"party_source_id": "c1", "party": {"name": "Customer"}, "row": row, "items": [{**line, "line_type": "product"}], "link": source}


SALES = {
  "s-fx": sale("F-1", link("customer", "2026-05-04", 11200, "EUR", 501), item(1000)),
  "s-sek": sale("F-2", link("customer", "2026-05-05", 125, "SEK", 502), item(100, 25, 25), **SEK),
  "s-gone": sale("F-3", link("customer", "2026-05-04", 11200, "EUR", 505), item(1000)),
  "s-conflict": sale("F-4", link("customer", "2026-05-05", 1008, "EUR", 503), item(90), subtotal=90, subtotal_sek=1008, total=90, total_sek=1008),
}
CREDIT = {
  "party_source_id": "supplier-1",
  "party": {"name": "Supplier"},
  "row": {
    "supplier_invoice_number": "K-1",
    "invoice_date": "2026-05-06",
    "due_date": "2026-06-05",
    "currency": "EUR",
    "exchange_rate": 11.3,
    "exchange_rate_date": "2026-05-06",
    "subtotal": 250,
    "subtotal_sek": 2825,
    "vat_amount": 0,
    "vat_amount_sek": 0,
    "total": 250,
    "total_sek": 2825,
    "vat_treatment": "standard_25",
    "status": "credited",
    "remaining_amount": 0,
    "is_credit_note": True,
  },
  "items": [item(250, account_number="4010")],
  "link": link("supplier", "2026-05-06", -2825, "EUR", 504),
}


def linked(entry: UUID, rate: dict[str, Any] | None = None) -> dict[str, Any]:
  """What the worker sends: the linker's report, with the values a foreign-currency invoice takes from its verifikat."""
  report = {"outcome": "linked", "journalEntryId": str(entry), "reason": "would link (dry run)"}
  return {"journal_entry_id": str(entry), "report": {**report, **({"sourceRate": rate} if rate else {})}}


def rate(total: int, total_sek: float, exchange_rate: float, day: str, **previous: float) -> dict[str, Any]:
  return {
    "total": total,
    "totalSek": total_sek,
    "subtotalSek": total_sek,
    "vatAmountSek": 0,
    "exchangeRate": exchange_rate,
    "exchangeRateDate": day,
    **previous,
  }


def booked(row: dict[str, Any]) -> tuple[Any, ...]:
  return row["total_sek"], row["subtotal_sek"], row["exchange_rate"]


def unrated(row: dict[str, Any]) -> dict[str, Any]:
  return {column: value for column, value in row.items() if column not in RATED}


async def test_writes_the_verifikats_sek_amount_onto_a_linked_foreign_currency_invoice_only_fenced_and_all_or_nothing(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "visma", "556000-0000")
  year = await insert_fiscal_period(session, registers.user_id, registers.company_id)

  # The verifikat the source booked, as the SIE import brought them in. A supplier credit note debits 2440.
  vouchers = [
    (date(2026, 5, 4), 501, (Line("1510", debit_amount="11234.50"), Line("3105", credit_amount="11234.50"))),
    (date(2026, 5, 5), 502, (Line("1510", debit_amount=125), Line("3001", credit_amount=100), Line("2611", credit_amount=25))),
    (date(2026, 5, 5), 503, (Line("1510", debit_amount=1000), Line("3105", credit_amount=1000))),
    (date(2026, 5, 6), 504, (Line("2440", debit_amount="2811.25"), Line("4010", credit_amount="2811.25"))),
  ]
  entries = [
    await registers.source_entry(year, number, "A", day, ("B", source), lines) for number, (day, source, lines) in enumerate(vouchers, start=1)
  ]
  for entry in entries:
    await post(session, entry)
  e_fx, e_sek, e_conflict, e_credit = entries
  ledger = await registers.ledger()

  await registers.start("salesInvoices", "supplierInvoices")
  await registers.page("salesInvoices", list(SALES))
  await registers.page("supplierInvoices", ["p-credit"])
  await registers.commit(SALES)
  await registers.commit({"p-credit": CREDIT})
  assert {(await registers.chunk(source_id)).state for source_id in (*SALES, "p-credit")} == {"imported"}
  await registers.advance()
  assert (await registers.job_row())["phase"] == "link"

  fx = {"s-fx": linked(e_fx, rate(1000, 11234.5, 11.2345, "2026-05-04", previousTotalSek=11200, previousExchangeRate=11.2))}
  sek = {"s-sek": linked(e_sek)}
  # The follow-up refuses a voucher that is not a posted verifikat of the company.
  gone = {"s-gone": {**fx["s-fx"], "journal_entry_id": str(uuid4())}}
  # The verifikat books 1 000.00 kr, not the 1 001.00 kr the record claims.
  conflict = {"s-conflict": linked(e_conflict, rate(90, 1001, 11.1222, "2026-05-05", previousTotalSek=1008, previousExchangeRate=11.2))}
  credit = {"p-credit": linked(e_credit, rate(250, 2811.25, 11.245, "2026-05-06", previousTotalSek=2825, previousExchangeRate=11.3))}

  async def link_at_source_rate(records: dict[str, dict[str, Any]], *, stale: bool = False) -> None:
    job_id, worker_id, attempt = registers.lease
    await migration.commit_provider_migration_source_rate_links(session, job_id, worker_id, attempt - stale, await registers.records(records))

  # A stale attempt writes nothing.
  with pytest.raises(RpcError, match="^MIGRATION_LEASE_LOST$"):
    await link_at_source_rate(fx, stale=True)
  # A value the verifikat does not book rolls the whole batch back, links included.
  with pytest.raises(RpcError, match="^MIGRATION_SOURCE_RATE_CONFLICT$"):
    await link_at_source_rate({**fx, **conflict})
  before = await registers.invoice("s-fx")
  assert before["journal_entry_id"] is None
  assert booked(before) == (11200, 11200, Decimal("11.2"))
  assert (await registers.chunk("s-fx")).state == "imported"

  credit_before = await registers.invoice("p-credit", "supplier_invoices")
  await link_at_source_rate({**fx, **sek, **gone, **credit})

  # The EUR invoice links its verifikat and carries what it books: 1 000 x 11.2345 = 11 234.50 kr, the 1510 debit.
  invoice = await registers.invoice("s-fx")
  assert invoice["journal_entry_id"] == e_fx
  assert booked(invoice) == (Decimal("11234.50"), Decimal("11234.50"), Decimal("11.2345"))
  assert (invoice["vat_amount_sek"], invoice["exchange_rate_date"]) == (0, date(2026, 5, 4))
  assert round(invoice["total"] * invoice["exchange_rate"], 2) == Decimal("11234.50")
  assert unrated(invoice) == unrated(before)
  assert (invoice["currency"], invoice["total"], invoice["status"]) == ("EUR", 1000, "sent")
  chunk = await registers.chunk("s-fx")
  assert (chunk.state, chunk.receipt["registration"]["sourceRate"]["totalSek"]) == ("done", 11234.5)
  # A link without source-rate values is written as before.
  plain = await registers.invoice("s-sek")
  assert (plain["journal_entry_id"], plain["total_sek"], plain["exchange_rate"]) == (e_sek, 125, None)
  # An invoice the follow-up refused keeps its own amounts.
  refused = await registers.invoice("s-gone")
  assert (refused["journal_entry_id"], refused["total_sek"], refused["exchange_rate"]) == (None, 11200, Decimal("11.2"))
  chunk = await registers.chunk("s-gone")
  assert (chunk.state, chunk.error_code) == ("needs_attention", "MIGRATION_VOUCHER_UNAVAILABLE")
  # The supplier credit note debits 2440 and is stored in magnitudes.
  note = await registers.invoice("p-credit", "supplier_invoices")
  assert note["registration_journal_entry_id"] == e_credit
  assert booked(note) == (Decimal("2811.25"), Decimal("2811.25"), Decimal("11.245"))
  assert (note["total"], note["is_credit_note"]) == (250, True)
  assert unrated(note) == unrated(credit_before)
  assert (await registers.chunk("p-credit")).state == "linked"

  # A replay after a lost response changes nothing.
  await link_at_source_rate({**fx, **credit})
  assert booked(await registers.invoice("s-fx")) == (Decimal("11234.50"), Decimal("11234.50"), Decimal("11.2345"))
  assert await registers.ledger() == ledger, "a journal entry or line was written"
