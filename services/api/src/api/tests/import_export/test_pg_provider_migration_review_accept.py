"""Port of tests/pg/provider-migration-review-accept.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-review-accept.sql: accepting a finished provider import with its open records listed, and a
retry that keeps what it retried.

The script's two halves run as two tests: the acceptance, and the review of a voucher link. Dropped: its two
has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from uuid import UUID, uuid4

import pytest
from api.migration_providers import service as migration
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import insert_user
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GOOD = {"good": {"row": {"name": "Good", "customer_type": "swedish_business"}}}
# The source left it without a name.
BAD = {"bad": {"row": {"name": None}}}
AMOUNTS = {"subtotal": 100, "subtotal_sek": 100, "vat_amount": 25, "vat_amount_sek": 25, "total": 125, "total_sek": 125}
INVOICE = {
  "party_source_id": "good",
  "party": {"name": "Good"},
  "row": {
    "invoice_number": "R-1",
    "document_type": "invoice",
    "invoice_date": "2026-01-05",
    "due_date": "2026-02-05",
    "currency": "SEK",
    **AMOUNTS,
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "status": "sent",
  },
  "items": [
    {"sort_order": 1, "description": "Test", "quantity": 1, "unit_price": 100, "line_total": 100, "vat_rate": 25, "vat_amount": 25, "line_type": "product"}
  ],
  "link": {"kind": "customer", "invoiceDate": "2026-01-05", "totalSek": 125, "invoiceNumber": "R-1", "sourceVoucher": {"series": "B", "number": 7}},
}


async def stopped_for_review(registers: ProviderRegisters) -> bool:
  job = await registers.job_row()
  return (job["phase"], job["state"]) == ("completed", "needs_attention")


async def test_accepts_a_finished_import_with_its_open_records_listed_and_refuses_an_unfinished_one(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "visma", "556000-0000")
  await registers.start("customers")
  await registers.page("customers", ["good", "bad"])
  await registers.commit({**GOOD, **BAD})

  async def accept(*, job_id: UUID | None = None, user_id: UUID | None = None) -> dict[str, object]:
    given = job_id or registers.job["id"], registers.company_id, user_id or registers.user_id
    return await migration.accept_provider_migration_job(session, *given)

  # A job still at work is never accepted: its unprocessed records would vanish.
  with pytest.raises(RpcError, match="^MIGRATION_NOT_ACCEPTABLE$"):
    await accept()
  await registers.advance(4)
  assert await stopped_for_review(registers)

  # A retry re-queues only the failed record and keeps its last code.
  await registers.retry()
  assert (await registers.chunk("good")).state == "done"
  bad = await registers.chunk("bad")
  assert (bad.state, bad.error_code, bad.receipt["previous_error_code"]) == ("pending", None, "23502")
  await registers.claim()
  await registers.commit(BAD)
  await registers.advance(4)
  bad = await registers.chunk("bad")
  assert (bad.state, bad.error_code, bad.receipt["previous_error_code"]) == ("needs_attention", "23502", "23502"), "not recognisable as unchanged"
  assert await stopped_for_review(registers)

  # Only a member accepts.
  with pytest.raises(RpcError, match="^MIGRATION_WRITE_FORBIDDEN$"):
    await accept(user_id=await insert_user(session))
  with pytest.raises(RpcError, match="^MIGRATION_JOB_NOT_FOUND$"):
    await accept(job_id=uuid4())
  assert await stopped_for_review(registers)

  accepted = await accept()
  assert (accepted["state"], accepted["review_accepted_by"]) == ("completed", registers.user_id)
  assert accepted["review_accepted_at"] is not None
  # The record that needs attention is still there, as it was: listed, not dropped.
  bad = await registers.chunk("bad")
  assert (bad.state, bad.error_code, bad.error_phase) == ("needs_attention", "23502", "import")
  assert (await registers.counts("customers"))["needs_attention"] == 1
  # A second acceptance (a lost response) answers with the same finished job, and a retry of it does nothing.
  assert (await accept())["review_accepted_at"] == accepted["review_accepted_at"]
  await registers.retry()
  assert await registers.state() == "completed"

  # The accepted job no longer holds the company: a new import can start.
  following = await registers.create("salesInvoices")
  assert following["id"] != accepted["id"]
  assert following["state"] == "queued"


async def test_a_voucher_link_review_keeps_what_it_found_until_a_later_outcome_replaces_it(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "visma", "556000-0000")
  await registers.start("salesInvoices")
  await registers.page("salesInvoices", ["inv-1"])
  await registers.commit({"inv-1": INVOICE})
  await registers.advance()
  review = {"kind": "registration", "outcome": "amountMismatch", "bookedSek": 120, "expectedSek": 125}
  await registers.follow_up({"inv-1": {"report": {"outcome": "amountMismatch"}, "error": "MIGRATION_REGISTRATION_REVIEW", "review": review}})
  chunk = await registers.chunk("inv-1")
  assert (chunk.state, chunk.error_code, chunk.error_phase) == ("needs_attention", "MIGRATION_REGISTRATION_REVIEW", "link")
  assert chunk.receipt["review"] == review
  assert chunk.receipt["link"]["invoiceNumber"] == "R-1", "the review overwrote the import receipt"
  await registers.advance(3)
  assert await stopped_for_review(registers)

  # It goes back to its own phase.
  await registers.retry()
  chunk = await registers.chunk("inv-1")
  assert (chunk.state, chunk.receipt["previous_error_code"]) == ("imported", "MIGRATION_REGISTRATION_REVIEW")
  await registers.claim()
  await registers.advance()
  # A code raised by name is stored by name, not as P0001, and the stale review goes.
  await registers.follow_up({"inv-1": {"error": "BOKIO_SOURCE_IDENTITY_MISMATCH"}})
  chunk = await registers.chunk("inv-1")
  assert chunk.error_code == "BOKIO_SOURCE_IDENTITY_MISMATCH"
  assert "review" not in chunk.receipt

  await registers.advance(3)
  await registers.retry()
  await registers.claim()
  await registers.advance()
  await registers.follow_up({"inv-1": {"report": {"outcome": "noRef"}}})
  chunk = await registers.chunk("inv-1")
  assert chunk.state == "done"
  assert not {"review", "previous_error_code"} & set(chunk.receipt), "a finished record kept its review traces"
  assert chunk.receipt["registration"]["outcome"] == "noRef"
  await registers.advance(3)
  job = await registers.job_row()
  assert (job["state"], job["review_accepted_at"]) == ("completed", None), "a clean job was marked as accepted"
  assert await registers.count("journal_entries") == 0
