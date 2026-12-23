"""Port of tests/pg/invoice-draft-has-no-verifikat.pg.test.ts (1 case), which ran
tests/pg/sql/invoice-draft-has-no-verifikat.sql (migration 20261011135841): "never lets a draft hold a verifikat, and
issues a draft the import links to its source verifikat".

An invoice with a verifikat is never a draft. The script asserts two things, one class each:

- the CHECK invoices_draft_has_no_verifikat refuses every way to reach a draft that holds a verifikat: runs now, on
  invoices inserted as the script's import leaves them;
- the import's link write marks a draft sent when it links the verifikat the source booked it with. Its RPCs are
  import_export's provider-migration services, still PortStubs, so this class is needs_stub.
"""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.migration_providers import service as migration
from api.tests.banking.pg_world import rows
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines, post, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CHECK = "invoices_draft_has_no_verifikat"
BOOKED = (Line("1510", debit_amount=125), Line("3001", credit_amount=100), Line("2611", credit_amount=25))
TOTALS = {"subtotal": 100, "vat_amount": 25, "total": 125}


@dataclass(frozen=True, slots=True)
class Vouchers:
  """The source's booking verifikat for each invoice, B57 to B59: Dr 1510 125, Cr 3001 100, Cr 2611 25."""

  seeded: Seeded
  draft: UUID
  sent: UUID
  spare: UUID


async def imported_voucher(session: AsyncSession, s: Seeded, number: int, entry_date: date, description: str, source_number: int) -> UUID:
  entry_id = await insert_draft_journal_entry(
    session, s, voucher_series="B", voucher_number=number, entry_date=entry_date, description=description, source_type="import"
  )
  await session.execute(
    text("UPDATE journal_entries SET source_voucher_series = 'B', source_voucher_number = :n WHERE id = :id"), {"n": source_number, "id": entry_id}
  )
  await insert_lines(session, entry_id, BOOKED)
  await post(session, entry_id)
  return entry_id


@pytest_asyncio.fixture
async def vouchers(session: AsyncSession) -> Vouchers:
  s = await seed_company(session)
  return Vouchers(
    s,
    draft=await imported_voucher(session, s, 1, date(2026, 5, 4), "Kundfaktura (2001)", 57),
    sent=await imported_voucher(session, s, 2, date(2026, 5, 5), "Kundfaktura (2002)", 58),
    spare=await imported_voucher(session, s, 3, date(2026, 5, 6), "Kundfaktura (2003)", 59),
  )


async def insert_invoice(session: AsyncSession, s: Seeded, customer_id: UUID, number: str, status: str, journal_entry_id: UUID | None) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency,
      subtotal, vat_amount, total, journal_entry_id)
    VALUES (:u, :c, :customer, :number, '2026-05-06', '2026-06-05', :status, 'SEK', :subtotal, :vat_amount, :total, :entry) RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    customer=customer_id,
    number=number,
    status=status,
    entry=journal_entry_id,
    **TOTALS,
  )


async def linked(session: AsyncSession, invoice_id: UUID) -> tuple[str, UUID | None]:
  [row] = await rows(session, "SELECT status, journal_entry_id FROM invoices WHERE id = :id", id=invoice_id)
  return row["status"], row["journal_entry_id"]


async def assert_no_write_reaches_a_draft_with_a_verifikat(
  session: AsyncSession, v: Vouchers, *, customer_id: UUID, plain_draft: UUID, linked_invoice: UUID
) -> None:
  """The script's closing block: three refused writes, then the order every in-app path keeps (issue, then link)."""
  async with refused(session, CHECK) as refusal:
    await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": v.spare, "i": plain_draft})
  assert refusal.sqlstate == "23514"
  async with refused(session, CHECK) as refusal:
    await session.execute(text("UPDATE invoices SET status = 'draft' WHERE id = :i"), {"i": linked_invoice})
  assert refusal.sqlstate == "23514"
  async with refused(session, CHECK) as refusal:
    await insert_invoice(session, v.seeded, customer_id, "F-4", "draft", v.spare)
  assert refusal.sqlstate == "23514"

  await session.execute(text("UPDATE invoices SET status = 'sent' WHERE id = :i"), {"i": plain_draft})
  await session.execute(text("UPDATE invoices SET journal_entry_id = :e WHERE id = :i"), {"e": v.spare, "i": plain_draft})
  assert await linked(session, plain_draft) == ("sent", v.spare)

  assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=v.seeded.company_id) == 3, "a journal entry was written"


class TestNoWriteReachesADraftThatHoldsAVerifikat:
  async def test_the_check_refuses_linking_a_draft_reverting_a_linked_invoice_and_inserting_one(self, session: AsyncSession, vouchers: Vouchers) -> None:
    s = vouchers.seeded
    customer_id = await scalar(
      session,
      "INSERT INTO customers (user_id, company_id, name, customer_type, country) VALUES (:u, :c, 'Customer', 'swedish_business', 'SE') RETURNING id",
      u=s.user_id,
      c=s.company_id,
    )
    plain = await insert_invoice(session, s, customer_id, "F-3", "draft", None)
    sent = await insert_invoice(session, s, customer_id, "F-2", "sent", vouchers.sent)
    await assert_no_write_reaches_a_draft_with_a_verifikat(session, vouchers, customer_id=customer_id, plain_draft=plain, linked_invoice=sent)


def record(chunk_id: UUID, number: str, invoice_date: str, status: str, source_number: int | None) -> dict[str, Any]:
  """One mapped sales invoice; `source_number` is the B voucher the source booked it with, if it names one."""
  link: dict[str, Any] = {"kind": "customer", "invoiceDate": invoice_date, "totalSek": 125, "currencyCode": "SEK"}
  if source_number is not None:
    link["sourceVoucher"] = {"series": "B", "number": source_number}
  return {
    "id": str(chunk_id),
    "party_source_id": "c1",
    "party": {"name": "Customer"},
    "row": {
      "invoice_number": number,
      "document_type": "invoice",
      "invoice_date": invoice_date,
      "due_date": "2026-06-03",
      "currency": "SEK",
      **TOTALS,
      **{f"{key}_sek": amount for key, amount in TOTALS.items()},
      "vat_treatment": "standard_25",
      "vat_rate": 25,
      "status": status,
    },
    "items": [
      {
        "sort_order": 1,
        "description": "Goods",
        "quantity": 1,
        "unit_price": 100,
        "line_total": 100,
        "vat_rate": 25,
        "vat_amount": 25,
        "line_type": "product",
      }
    ],
    "link": link,
  }


def link_report(chunk_id: UUID, entry_id: UUID) -> dict[str, Any]:
  report = {"outcome": "linked", "reason": "would link (dry run)", "journalEntryId": str(entry_id)}
  return {"id": str(chunk_id), "journal_entry_id": str(entry_id), "report": report}


@pytest.mark.needs_stub("api.migration_providers.service.create_provider_migration_job")
class TestTheImportIssuesADraftItLinksToItsSourceVerifikat:
  async def test_links_and_issues_the_draft_in_one_write_and_leaves_the_others_as_they_were(self, session: AsyncSession, vouchers: Vouchers) -> None:
    s, consent, worker = vouchers.seeded, uuid4(), uuid4()
    await session.execute(
      text("INSERT INTO provider_consents (id, company_id, name, provider, org_number) VALUES (:id, :c, 'Draft verifikat test', 'visma', '556000-0000')"),
      {"id": consent, "c": s.company_id},
    )
    await session.execute(
      text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'visma', 'not-a-real-token')"), {"id": consent}
    )

    job = await migration.create_provider_migration_job(session, s.company_id, s.user_id, consent, ["salesInvoices"], None)
    job = await migration.claim_provider_migration_job(session, worker, job["id"])
    claim = (job["id"], worker, job["attempt"])
    fetched = [{"source_id": source_id, "payload": "cipher", "payload_hash": "hash"} for source_id in ("s-draft", "s-sent", "s-plain")]
    await migration.save_provider_migration_page(session, *claim, "salesInvoices", 1, fetched, None)

    async def chunks(column: str) -> dict[str, Any]:
      found = await rows(session, f"SELECT source_id, {column} AS value FROM migration_job_chunks WHERE job_id = :j", j=job["id"])
      return {row["source_id"]: row["value"] for row in found}

    chunk = await chunks("id")
    # F-1 arrives as a draft although the source booked it (the Visma mapper's old fallback), F-2 as sent, F-3 as a
    # draft with no voucher at the source.
    await migration.commit_provider_migration_records(
      session,
      *claim,
      [
        record(chunk["s-draft"], "F-1", "2026-05-04", "draft", 57),
        record(chunk["s-sent"], "F-2", "2026-05-05", "sent", 58),
        record(chunk["s-plain"], "F-3", "2026-05-06", "draft", None),
      ],
    )
    assert await chunks("state") == dict.fromkeys(chunk, "imported"), "fixture records were not imported"
    invoice = await chunks("target_id")
    assert await linked(session, invoice["s-draft"]) == ("draft", None), "F-1 was not imported as an unlinked draft"

    await migration.advance_provider_migration_job(session, *claim)
    assert await scalar(session, "SELECT phase FROM migration_jobs WHERE id = :j", j=job["id"]) == "link"
    await migration.commit_provider_migration_followup(
      session,
      *claim,
      [
        link_report(chunk["s-draft"], vouchers.draft),
        link_report(chunk["s-sent"], vouchers.sent),
        {"id": str(chunk["s-plain"]), "report": {"outcome": "noRef", "reason": "the provider named no voucher"}},
      ],
    )

    # The draft the source booked is linked and issued in one write; an issued invoice links and keeps its status; a
    # draft without a source voucher stays a draft.
    assert await linked(session, invoice["s-draft"]) == ("sent", vouchers.draft)
    assert await linked(session, invoice["s-sent"]) == ("sent", vouchers.sent)
    assert await linked(session, invoice["s-plain"]) == ("draft", None)
    state = await chunks("state")
    assert (state["s-draft"], state["s-sent"]) == ("done", "done")

    customer_id = await scalar(session, "SELECT customer_id FROM invoices WHERE id = :i", i=invoice["s-plain"])
    await assert_no_write_reaches_a_draft_with_a_verifikat(
      session, vouchers, customer_id=customer_id, plain_draft=invoice["s-plain"], linked_invoice=invoice["s-sent"]
    )
