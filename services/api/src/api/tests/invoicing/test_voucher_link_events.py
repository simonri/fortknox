"""src/lib/invoices/__tests__/voucher-link-events.test.ts (invoicing.delta.12): the basis on the payment event of a voucher
link. The queued answers of the TS are rows here."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices.voucher_matching_shared import voucher_link_events
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def link(session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
  """A 100 EUR supplier invoice and the verifikat of 2026-05-05 that paid it."""
  invoice = await insert_supplier_invoice(session, company, user.id, total=100, remaining_amount=100, currency="EUR", exchange_rate=11)
  period = await insert_period(session, company, user.id)
  entry, _ = await insert_entry(session, company, user.id, period, [("2440", 1100, 0), ("1930", 0, 1100)], entry_date=date(2026, 5, 5))
  return {"side": "supplier", "invoice_id": invoice, "journal_entry_id": entry}


class TestVoucherLinkEventsTheBasisOnTheEvent:
  async def test_says_what_the_payment_row_says_a_rule_door_names_its_rule(self, session: AsyncSession, company: UUID, link: dict[str, Any]) -> None:
    [event] = await voucher_link_events(session, company, **link, link_basis="rule_ocr_reference")
    assert event["evidence"]["link_basis"] == "rule_ocr_reference"
    assert (event["occurredOn"], event["currency"], event["amount"]) == ("2026-05-05", "EUR", 100)

  async def test_records_a_person_when_the_door_names_nothing(self, session: AsyncSession, company: UUID, link: dict[str, Any]) -> None:
    [event] = await voucher_link_events(session, company, **link)
    assert event["evidence"]["link_basis"] == "user_confirmed"
