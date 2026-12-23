"""Port of src/app/api/invoices/[id]/finalize/__tests__/route.test.ts (10): POST /invoices/{id}/finalize.

The draft rows are inserted; generate_invoice_number is ported (api.invoices.numbering) and allocates from the
company_settings counter the test writes. The failing re-read is a patched read raising a database error.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.events.bus import event_bus
from api.invoices import endpoints
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, invoice_row, upsert_settings
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE_ID = UUID("1b1c3c2e-6f0a-4e8e-9a51-0d6c1c6a0f01")


def spy_emits(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  emitted: list[Any] = []
  real = event_bus.emit

  async def emit(evt: Any, **kwargs: Any) -> Any:
    emitted.append(evt)
    return await real(evt, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  return emitted


async def counter(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one()


def post(client: httpx.AsyncClient) -> Any:
  return client.post(f"/invoices/{INVOICE_ID}/finalize")


async def test_finalizes_an_unnumbered_draft_allocates_a_number_and_emits_invoice_created(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, invoice_prefix="2026", next_invoice_number=1)
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="invoice")
  emitted = spy_emits(monkeypatch)
  res = await post(client)
  assert res.status_code == 200
  assert res.json()["data"]["invoice_number"] == "2026001"
  assert res.json()["data"]["customer"]["name"] == "Test AB"
  assert res.json()["data"]["items"] == []
  assert [e.type for e in emitted] == ["invoice.created"]
  assert (await invoice_row(session, INVOICE_ID))["invoice_number"] == "2026001"


async def test_answers_a_series_that_already_has_a_higher_number_with_the_number_that_continues_it_and_keeps_the_draft(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  # An import left 667 and 668 above the counter's hole.
  await upsert_settings(session, company, user.id, invoice_prefix=None, next_invoice_number=1)
  await insert_invoice(session, company, user.id, status="sent", invoice_number="667")
  await insert_invoice(session, company, user.id, status="sent", invoice_number="668")
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="invoice")
  emitted = spy_emits(monkeypatch)
  res = await post(client)
  assert res.status_code == 409
  error = res.json()["error"]
  assert error["code"] == "INVOICE_NUMBER_SERIES_BEHIND"
  assert "upp till 668" in error["message"]
  assert "669 eller högre" in error["message"]
  assert error["details"] == {"prefix": "", "highest_number": 668, "first_allowed": 669}
  assert emitted == []
  assert (await invoice_row(session, INVOICE_ID))["invoice_number"] is None
  assert await counter(session, company) == 1


@pytest.mark.parametrize("linked", [False, True], ids=["imported without a link", "linked to its original"])
async def test_refuses_a_credit_note_and_spends_no_number_on_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
  await upsert_settings(session, company, user.id, next_invoice_number=1)
  original = await insert_invoice(session, company, user.id, status="sent", invoice_number="EXT-1") if linked else None
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="invoice", total=Decimal(-500), credited_invoice_id=original)
  emitted = spy_emits(monkeypatch)
  res = await post(client)
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "INVOICE_CREDIT_NOTE_NOT_ISSUABLE"
  assert await counter(session, company) == 1
  assert emitted == []


async def test_refuses_a_draft_whose_customer_was_deleted_and_spends_no_number_on_it_crm_263(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await upsert_settings(session, company, user.id, next_invoice_number=1)
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="invoice", customer_id=None)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_CUSTOMER_MISSING"
  assert await counter(session, company) == 1


async def test_returns_404_invoice_not_found_when_the_invoice_does_not_exist(client: httpx.AsyncClient, company: UUID) -> None:
  res = await post(client)
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "INVOICE_NOT_FOUND"


async def test_rejects_a_draft_that_already_has_a_number_with_invoice_finalize_not_draft(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await insert_invoice(session, company, user.id, id=INVOICE_ID, invoice_number="F-2026001", document_type="invoice")
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FINALIZE_NOT_DRAFT"


async def test_rejects_a_non_draft_invoice_with_invoice_finalize_not_draft(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  # A sent row always carries a number in the database; the status check comes first either way.
  await insert_invoice(session, company, user.id, id=INVOICE_ID, status="sent", invoice_number="F001", document_type="invoice")
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FINALIZE_NOT_DRAFT"


async def test_rejects_a_self_billed_draft_counterparty_document_no_f_number_allocation(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, next_invoice_number=1)
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="invoice", is_self_billed=True, external_invoice_number="EXT-1")
  emitted = spy_emits(monkeypatch)
  res = await post(client)
  assert res.status_code == 409
  assert res.json()["error"]["code"] == "INVOICE_FINALIZE_NOT_DRAFT"
  assert emitted == []
  assert await counter(session, company) == 1


async def test_returns_500_invoice_finalize_incomplete_and_emits_nothing_when_the_re_read_fails_after_numbering(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, next_invoice_number=1)
  await insert_invoice(session, company, user.id, id=INVOICE_ID, document_type="invoice")

  async def failing(*args: Any) -> Any:
    raise DBAPIError("SELECT", {}, Exception("transient db error"))

  monkeypatch.setattr(endpoints, "select_invoice_with_customer_and_items", failing)
  emitted = spy_emits(monkeypatch)
  res = await post(client)
  assert res.status_code == 500
  assert res.json()["error"]["code"] == "INVOICE_FINALIZE_INCOMPLETE"
  # No invoice.created emitted with a hollow payload.
  assert emitted == []
