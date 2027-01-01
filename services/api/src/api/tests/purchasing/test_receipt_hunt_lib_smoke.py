"""A smoke run of the receipt-hunt libs ported early by purchasing.api.01 (lib/receipt-hunt/hunt.ts, select.ts, fx.ts,
adjudicate.ts, mail-intelligence.ts, ingest.ts) against rows. Their own TS tests stay with purchasing.api.04/05;
these cases only exercise the reads and the staging write once, over agent's scoreUnderlagCandidates and getRiskLevel
stubs answered here, and pin the pure guards the routes lean on (resolve_allowlist, can_have_email_receipt,
receipt_identity).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent
from api.agent.context import underlag_candidates
from api.expenses.receipt_hunt import hunt, select
from api.mail import service as mail
from api.models.user import User
from api.tests.banking.conftest import insert_document, insert_inbox_item, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def matcher(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """scoreUnderlagCandidates answers one strong candidate per pool item, best first."""
  scored: list[dict[str, Any]] = []

  def score(tx: Any, items: list[Any]) -> list[dict[str, Any]]:
    out = [
      {
        "inbox_item_id": item["id"],
        "document_id": item["document_id"],
        "merchant_name": "Kontorsbolaget AB",
        "receipt_date": tx["date"],
        "total_amount": abs(tx["amount"]),
        "vat_amount": None,
        "currency": "SEK",
        "confidence": 0.9,
        "amountSource": "total",
        "amountAgrees": True,
        "matchReasons": ["Belopp stämmer"],
        "channelContext": None,
      }
      for item in items
    ]
    scored.extend(out)
    return out

  monkeypatch.setattr(underlag_candidates, "score_underlag_candidates", score)
  monkeypatch.setattr(agent, "get_risk_level", lambda _t: "low")
  monkeypatch.setattr(mail, "mail_search_is_configured", lambda: False)
  monkeypatch.setattr(mail, "release_mail_search_cache", lambda: None)
  return scored


async def test_stages_one_attach_proposal_for_an_unbooked_purchase_with_a_held_receipt(
  session: AsyncSession, company: UUID, user: User, matcher: list[dict[str, Any]]
) -> None:
  recent = (datetime.now(UTC) - timedelta(days=5)).date()
  tx = await insert_transaction(session, company, user.id, amount=Decimal("-1250"), tx_date=recent, description="KONTORSBOLAGET")
  # Too small to hunt, and too old.
  await insert_transaction(session, company, user.id, amount=Decimal("-50"), tx_date=recent)
  await insert_transaction(session, company, user.id, amount=Decimal("-900"), tx_date=recent - timedelta(days=400))
  document = await insert_document(session, company, user.id)
  item = await insert_inbox_item(session, company, user.id, document_id=document)

  result = await hunt.hunt_company(session, str(company), "run-1", {"searchMail": True})
  assert (result["candidates"], result["poolSize"], result["proposed"]) == (1, 1, 1)
  assert result["mail"] == {"searchable": 0, "searched": 0, "withCandidates": 0, "ingested": 0, "searchFailures": 0, "candidates": []}
  row = (
    (
      await session.execute(
        text("SELECT * FROM pending_operations WHERE company_id = :c AND operation_type = 'attach_document_to_transaction'"), {"c": company}
      )
    )
    .mappings()
    .one()
  )
  assert row["params"] == {"transaction_id": str(tx), "document_id": str(document)}
  assert (row["actor_type"], row["actor_label"], row["risk_level"], str(row["user_id"])) == ("cron", "Kvittojakten", "low", str(user.id))
  assert row["title"] == "Koppla underlag: kvitto.pdf → Kontorsbolaget AB"
  assert row["agent_metadata"]["decided_by"] == "matcher"
  assert row["agent_metadata"]["inbox_item_id"] == str(item)
  assert row["preview_data"]["existing_document_is_rakenskapsinformation"] is False

  # The staged proposal claims the purchase: a second run asks nothing.
  again = await hunt.hunt_company(session, str(company), "run-2")
  assert again["proposed"] == 0


async def test_a_company_with_no_purchases_reads_no_pool(session: AsyncSession, company: UUID, matcher: list[dict[str, Any]]) -> None:
  assert await hunt.hunt_company(session, str(company), "run-1") == {"companyId": str(company), "candidates": 0, "poolSize": 0, "proposed": 0}
  assert matcher == []


async def test_resolve_allowlist_is_fail_safe() -> None:
  assert hunt.resolve_allowlist(None) == []
  assert hunt.resolve_allowlist(" , ,, ") == []
  assert hunt.resolve_allowlist("co-1, co-2") == ["co-1", "co-2"]


async def test_salary_and_tax_runs_have_no_emailed_receipt() -> None:
  assert select.can_have_email_receipt("Lön november") is False
  assert select.can_have_email_receipt("Inbetalning skat BG 000005") is False
  assert select.can_have_email_receipt("LÖN") is False
  assert select.can_have_email_receipt("Elgiganten") is True
  assert select.can_have_email_receipt("Lönsamhet AB") is True
  assert select.can_have_email_receipt(None) is True


async def test_receipt_identity_keeps_the_date_and_the_ore() -> None:
  key = select.receipt_identity({"vendor": "Anthropic, PBC", "amount": 180.0, "currency": "EUR", "date": "2026-06-01"})
  assert key.endswith("::180::eur::2026-06-01")
  assert (
    select.receipt_identity({"vendor": None, "amount": 1, "currency": None, "messageId": "M1", "attachmentName": "Invoice.pdf"}) == "v1::file::m1::invoice.pdf"
  )
