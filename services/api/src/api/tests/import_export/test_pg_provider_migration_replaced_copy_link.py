"""Port of tests/pg/provider-migration-replaced-copy-link.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-replaced-copy-link.sql: after an SIE re-sync replaced a fiscal year, an invoice that still
points at the reversed first copy of its verifikat moves to the live copy, and only when the database proves it is the same
source voucher in the same fiscal year.

Dropped: the script's two has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.migration_providers import service as migration
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, post, scalar
from api.tests.import_export.arcim import insert_sie_import
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SALE = (Line("1510", debit_amount=125), Line("3001", credit_amount=100), Line("2611", credit_amount=25))
PURCHASE = (Line("2440", credit_amount=125), Line("5010", debit_amount=100), Line("2641", debit_amount=25))
AMOUNTS = {"currency": "SEK", "subtotal": 100, "subtotal_sek": 100, "vat_amount": 25, "vat_amount_sek": 25, "total": 125, "total_sek": 125}
ITEM = {"sort_order": 1, "description": "Goods", "quantity": 1, "unit_price": 100, "line_total": 100, "vat_amount": 25}


def link(kind: str, day: str, series: str, number: int) -> dict[str, Any]:
  return {"kind": kind, "invoiceDate": day, "totalSek": 125, "currencyCode": "SEK", "sourceVoucher": {"series": series, "number": number}}


def sale(invoice_number: str, day: str, source_number: int) -> dict[str, Any]:
  header = {"invoice_number": invoice_number, "document_type": "invoice", "invoice_date": day, "due_date": "2026-06-03", "status": "sent"}
  return {
    "party_source_id": "c1",
    "party": {"name": "Customer"},
    "row": {**header, **AMOUNTS, "vat_treatment": "standard_25", "vat_rate": 25},
    "items": [{**ITEM, "vat_rate": 25, "line_type": "product"}],
    "link": link("customer", day, "B", source_number),
  }


PURCHASED = {
  "party_source_id": "supplier-1",
  "party": {"name": "Supplier"},
  "row": {
    "supplier_invoice_number": "501",
    "invoice_date": "2026-05-06",
    "due_date": "2026-06-05",
    **AMOUNTS,
    "vat_treatment": "standard_25",
    "status": "registered",
    "remaining_amount": 125,
    "is_credit_note": False,
  },
  "items": [{**ITEM, "account_number": "5010", "vat_rate": 0.25}],
  "link": link("supplier", "2026-05-06", "D", 10),
}


def moved(entry: UUID, replaces: UUID | None = None) -> dict[str, Any]:
  """What the worker sends: the linker's report of a link, or of one moved from another entry."""
  report = {"outcome": "linked", "reason": "would link (dry run)", "journalEntryId": str(entry)}
  return {"journal_entry_id": str(entry), "report": {**report, **({"replacesJournalEntryId": str(replaces)} if replaces else {})}}


async def test_moves_a_registration_link_from_the_reversed_copy_an_sie_resync_left_only_for_the_same_source_voucher_and_year(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "fortnox", "556000-0000")
  company_id, user_id = registers.company_id, registers.user_id
  year = {
    y: await insert_fiscal_period(session, user_id, company_id, name=str(y), period_start=date(y, 1, 1), period_end=date(y, 12, 31)) for y in (2025, 2026)
  }
  # 2025, the first 2026 import, and the re-sync that replaced it.
  previous, first, second = [UUID(await insert_sie_import(session, company_id, user_id, status=status)) for status in ("completed", "replaced", "completed")]

  # The source ref (B57, B58, D10) is carried by the first copy and again by the live one. B59 has no copy; B61 also sits on
  # a posted manual entry, and B62 on a verifikat of the year before.
  fy = year[2026]
  copy = await registers.source_entry(fy, 1, "B", date(2026, 5, 4), ("B", 57), SALE, (first, 0))
  copy2 = await registers.source_entry(fy, 2, "B", date(2026, 5, 5), ("B", 58), SALE, (first, 1))
  supplier_copy = await registers.source_entry(fy, 3, "D", date(2026, 5, 6), ("D", 10), PURCHASE, (first, 2))
  manual = await registers.source_entry(fy, 4, "B", date(2026, 5, 8), ("B", 61), SALE)
  live = await registers.source_entry(fy, 5, "B", date(2026, 5, 4), ("B", 57), SALE, (second, 0))
  live2 = await registers.source_entry(fy, 6, "B", date(2026, 5, 5), ("B", 58), SALE, (second, 1))
  supplier_live = await registers.source_entry(fy, 7, "D", date(2026, 5, 6), ("D", 10), PURCHASE, (second, 2))
  live3 = await registers.source_entry(fy, 8, "B", date(2026, 5, 7), ("B", 59), SALE, (second, 3))
  live4 = await registers.source_entry(fy, 9, "B", date(2026, 5, 8), ("B", 61), SALE, (second, 4))
  live5 = await registers.source_entry(fy, 10, "B", date(2026, 5, 11), ("B", 62), SALE, (second, 5))
  year_before = await registers.source_entry(year[2025], 1, "B", date(2025, 5, 12), ("B", 62), SALE, (previous, 0))
  for entry in (copy, copy2, supplier_copy, manual, year_before):
    await post(session, entry)

  # The re-sync reverses the first copies, each with a posted Makulering, and only then posts the second import.
  copies = [(copy, fy, SALE), (copy2, fy, SALE), (supplier_copy, fy, PURCHASE), (year_before, year[2025], SALE)]
  for number, (original, period, lines) in enumerate(copies, start=101):
    storno = await insert_posted_journal_entry(
      session,
      Seeded(user_id, company_id, period),
      voucher_number=number,
      voucher_series="M",
      entry_date=await scalar(session, "SELECT entry_date FROM journal_entries WHERE id = :id", id=original),
      description="Makulering",
      source_type="storno",
      reverses_id=original,
      lines=[Line(line.account_number, debit_amount=line.credit_amount, credit_amount=line.debit_amount) for line in lines],
    )
    await session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :id"), {"s": storno, "id": original})
  for entry in (live, live2, supplier_live, live3, live4, live5):
    await post(session, entry)
  ledger = await registers.ledger()

  await registers.start("salesInvoices", "supplierInvoices")
  await registers.page("salesInvoices", ["s-move", "s-fresh", "s-other", "s-posted", "s-year"])
  await registers.page("supplierInvoices", ["p-move"])
  await registers.commit(
    {
      "s-move": sale("F-1", "2026-05-04", 57),
      "s-fresh": sale("F-2", "2026-05-05", 58),
      "s-other": sale("F-3", "2026-05-07", 59),
      "s-posted": sale("F-4", "2026-05-08", 61),
      "s-year": sale("F-5", "2026-05-11", 62),
    }
  )
  await registers.commit({"p-move": PURCHASED})
  assert await scalar(session, "SELECT count(*) FROM migration_job_chunks WHERE job_id = :j AND state = 'imported'", j=registers.job["id"]) == 6

  # What an earlier run left: links to the entries that are now reversed (or, for F-4, to the other posted entry).
  for source_id, linked in (("s-move", copy), ("s-other", copy2), ("s-posted", manual), ("s-year", year_before)):
    target = (await registers.chunk(source_id)).target_id
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :id"), {"e": linked, "id": target})
  target = (await registers.chunk("p-move")).target_id
  await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :e WHERE id = :id"), {"e": supplier_copy, "id": target})
  await registers.advance()
  assert (await registers.job_row())["phase"] == "link"

  # A stale attempt writes nothing.
  job_id, worker_id, attempt = registers.lease
  with pytest.raises(RpcError, match="^MIGRATION_LEASE_LOST$"):
    await migration.commit_provider_migration_followup(session, job_id, worker_id, attempt - 1, await registers.records({"s-move": moved(live, copy)}))

  await registers.follow_up(
    {
      # The reversed copy of the same source voucher: the link moves.
      "s-move": moved(live, copy),
      # No copy involved: linked from NULL.
      "s-fresh": moved(live2),
      # A reversed entry of another source voucher (B58 for a B59 target).
      "s-other": moved(live3, copy2),
      # A posted entry with the same ref is not a reversed copy.
      "s-posted": moved(live4, manual),
      # The same ref a year earlier is another verifikat.
      "s-year": moved(live5, year_before),
      # A supplier invoice moves the same way.
      "p-move": moved(supplier_live, supplier_copy),
    }
  )
  chunk = await registers.chunk("s-move")
  assert (chunk.state, chunk.receipt["registration"]["replacesJournalEntryId"]) == ("done", str(copy))
  assert (await registers.chunk("s-fresh")).state == "done"
  links = {source_id: (await registers.invoice(source_id))["journal_entry_id"] for source_id in ("s-move", "s-fresh", "s-other", "s-posted", "s-year")}
  assert links == {"s-move": live, "s-fresh": live2, "s-other": copy2, "s-posted": manual, "s-year": year_before}
  for source_id in ("s-other", "s-posted", "s-year"):
    chunk = await registers.chunk(source_id)
    assert (chunk.state, chunk.error_code) == ("needs_attention", "MIGRATION_VOUCHER_UNAVAILABLE"), source_id
  assert (await registers.invoice("p-move", "supplier_invoices"))["registration_journal_entry_id"] == supplier_live
  assert (await registers.chunk("p-move")).state == "linked"

  # Nothing in the ledger moved: no entry or line was written or changed.
  assert await registers.ledger() == ledger
