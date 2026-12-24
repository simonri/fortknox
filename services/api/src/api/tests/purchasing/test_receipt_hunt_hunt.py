"""Port of src/lib/receipt-hunt/__tests__/hunt.test.ts (5): huntCompany's read/write shell. A dry run cannot write, and a
real run stages exactly one operation per proposal with the shape the approval card reads.

The TS seeded a PostgREST stand-in that ignored the query filters; here the purchase, the document and the inbox item
are rows the real reads filter. The purchase is dated a few days back rather than on the TS's fixed 2026-05-02, since
the real read applies the 12-month lookback. agent's scoreUnderlagCandidates and getRiskLevel run as their TS
behavior (purchasing_fakes) while they are stubs.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.observability.trace_context import run_with_trace
from api.expenses.receipt_hunt import hunt
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction
from api.tests.fixtures.pg import insert_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TX_DATE = (datetime.now(UTC) - timedelta(days=5)).date()


async def seed(session: AsyncSession, company: UUID, user: User, *, journal_entry_id: UUID | None = None) -> tuple[str, str]:
  """TX (CIRCLE K 421, -438.75 kr) and ITEM (Circle K's receipt for the same day and total) over circlek.pdf."""
  tx = await insert_transaction(
    session, company, user.id, amount=Decimal("-438.75"), tx_date=TX_DATE, description="CIRCLE K 421", merchant_name="Circle K", amount_sek=Decimal("-438.75")
  )
  document = await insert_document(session, company, user.id, file_name="circlek.pdf", journal_entry_id=journal_entry_id)
  await insert_inbox_item(
    session,
    company,
    user.id,
    document_id=document,
    extracted_data=json.dumps(
      {
        "supplier": {"name": "Circle K"},
        "invoice": {"invoiceDate": TX_DATE.isoformat(), "currency": "SEK"},
        "totals": {"total": 438.75, "vatAmount": 87.75},
      }
    ),
  )
  return str(tx), str(document)


async def staged(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  result = await session.execute(text("SELECT * FROM pending_operations WHERE company_id = :c"), {"c": company})
  return [dict(r) for r in result.mappings()]


class TestHuntCompany:
  async def test_writes_nothing_on_a_dry_run_but_returns_what_it_would_have_staged(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx, document = await seed(session, company, user)

    async def no_write(*args: Any, **kwargs: Any) -> Any:
      raise AssertionError("dry run must not write")

    monkeypatch.setattr(hunt, "insert_rows", no_write)

    result = await hunt.hunt_company(session, str(company), "run-1", {"dryRun": True})

    assert await staged(session, company) == []
    assert result["proposed"] == 1
    proposal = result.get("proposals", [])[0]
    assert (proposal["transaction_id"], proposal["document_id"]) == (tx, document)

  async def test_stages_one_operation_per_proposal_shaped_for_the_approval_card(self, session: AsyncSession, company: UUID, user: User) -> None:
    tx, document = await seed(session, company, user)

    result = await hunt.hunt_company(session, str(company), "run-1")

    assert result["proposed"] == 1
    [row] = await staged(session, company)
    assert row["operation_type"] == "attach_document_to_transaction"
    # The executor reads exactly these two params and nothing else.
    assert row["params"] == {"transaction_id": tx, "document_id": document}
    # AttachDocumentPreview treats an absent flag as potentially destructive, so it is present and false.
    assert row["preview_data"]["existing_document_is_rakenskapsinformation"] is False
    assert row["preview_data"]["will_overwrite_existing"] is False
    assert row["agent_metadata"]["run_id"] == "run-1"
    assert row["actor_type"] == "cron"
    # Outside a request scope: no trace.
    assert row["trace_id"] is None

  async def test_stamps_the_trace_id_of_the_run_that_staged_the_proposals(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed(session, company, user)
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"

    await run_with_trace(trace_id, lambda: hunt.hunt_company(session, str(company), "run-1"))

    assert [row["trace_id"] for row in await staged(session, company)] == [trace_id]

  async def test_does_not_stage_when_the_company_has_no_members_to_ask(self, session: AsyncSession, user: User) -> None:
    lonely = await insert_company(session, user.id, name="Utan medlemmar AB")
    await seed(session, lonely, user)

    result = await hunt.hunt_company(session, str(lonely), "run-1")

    assert result.get("skippedNoOwner") is True
    assert result["proposed"] == 0
    assert await staged(session, lonely) == []

  async def test_ignores_a_receipt_whose_document_is_already_anchored_to_a_verifikat(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The pool reads document_attachments on journal_entry_id IS NULL, so an anchored document is not attachable.
    entry = await posted_entry(session, company, user)
    await seed(session, company, user, journal_entry_id=entry)

    result = await hunt.hunt_company(session, str(company), "run-1")

    assert result["poolSize"] == 0
    assert result["proposed"] == 0
    assert await staged(session, company) == []
