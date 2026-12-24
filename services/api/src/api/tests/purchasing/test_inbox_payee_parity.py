"""Port of src/lib/payments/__tests__/inbox-payee-parity.test.ts (3 cases over three doors; accounted#15): every door that
registers a supplier invoice from an inbox item stores the same account the document states, from the same reading of its
extraction (inboxStatedPaymentDetails), and the supplier card only gains what it lacks.

One extraction and one supplier card, three doors: the dashboard and v1 convert (convert_inbox_item_to_supplier_invoice),
the privately paid create (create_supplier_invoice with inbox_item_id) and the MCP approval (commit_pending_operation on
create_supplier_invoice_from_inbox). The item, the card, the settings and the stored invoice are rows; the claims writer is
the only seam (`seams`), as in the TS. The TS read the update payload of the card; here the card's row is read back.

No door stores the stated account at b0b481b9d, so each case waits for its door's own chunk: the convert is agent.api.20
(src/lib/operations/inbox-convert.ts), the create is purchasing.delta.11, the approval is agent's stub.
"""

import csv
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.agent.service import commit_pending_operation
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.documents.inbox_convert import OperationContext, convert_inbox_item_to_supplier_invoice
from api.supplier_invoices.create import create_supplier_invoice
from api.tests.port_manifest import CLOSED, MANIFEST, behind_pin
from api.tests.purchasing.si_fakes import INBOX_UUID, VALID_UUID, Seams, put, rows, seams, stub_registration
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["seams"]

SUPPLIER_ID = VALID_UUID
ITEM_ID = INBOX_UUID
log = structlog.get_logger("inbox-payee-parity-test")

# What the scan read: a bankgiro, an IBAN with spaces and a BIC.
EXTRACTED = {"supplier": {"name": "Derome Bygg AB", "bankgiro": "9020-0007", "iban": "SE45 5000 0000 0583 9825 7466", "bic": "ESSESESS"}}
# The columns every door must store: validated, the IBAN without spaces.
STATED = {"payee_bankgiro": "9020-0007", "payee_plusgiro": None, "payee_iban": "SE4550000000058398257466", "payee_bic": "ESSESESS"}

BODY: dict[str, Any] = {
  "supplier_id": SUPPLIER_ID,
  "supplier_invoice_number": "F-2026-001",
  "invoice_date": "2026-09-15",
  "due_date": "2026-10-15",
  "items": [{"description": "Konsulttjänster", "amount": 1000, "account_number": "6200", "vat_rate": 0.25}],
}


async def dashboard_convert(s: Seams) -> None:
  async def emit(_event: Any) -> None:
    return None

  ctx = OperationContext(session=s.session, company_id=s.company, user_id=s.user.id, log=log)
  outcome = await convert_inbox_item_to_supplier_invoice(ctx, ITEM_ID, CreateSupplierInvoiceSchema.model_validate(BODY), emit=emit)
  assert outcome.ok is True, outcome


async def privately_paid_create(s: Seams) -> None:
  result = await create_supplier_invoice(s.session, s.company, s.user.id, log, {**BODY, "paid_with_private_funds": True, "inbox_item_id": ITEM_ID})
  assert result.ok is True, result


async def mcp_approval(s: Seams) -> None:
  # As gnubok_create_supplier_invoice_from_inbox stages it: nothing payee-shaped.
  params = {
    "inbox_item_id": ITEM_ID,
    "supplier_id": SUPPLIER_ID,
    "document_id": None,
    "supplier_invoice_number": "F-2026-001",
    "invoice_date": "2026-09-15",
    "due_date": "2026-10-15",
    "currency": "SEK",
    "exchange_rate": None,
    "vat_treatment": "standard_25",
    "subtotal": 1000,
    "vat_amount": 250,
    "total": 1250,
    "notes": None,
    "items": [
      {
        "description": "Konsulttjänster",
        "quantity": 1,
        "unit": "st",
        "unit_price": 1000,
        "line_total": 1000,
        "account_number": "6200",
        "vat_rate": 0.25,
        "vat_amount": 250,
      }
    ],
  }
  operation = await put(
    s.session,
    "pending_operations",
    {
      "user_id": s.user.id,
      "company_id": s.company,
      "operation_type": "create_supplier_invoice_from_inbox",
      "title": "test",
      "params": params,
      "risk_level": "medium",
    },
  )
  result = await commit_pending_operation(s.session, s.user.id, s.company, operation, commit_method="user_accept", actor={"type": "user"})
  assert result["status"] == "committed", result


def _chunk_open(chunk: str) -> bool:
  with (MANIFEST / "chunks.csv").open() as f:
    return any(r["chunk"] == chunk and r["status"] not in CLOSED for r in csv.DictReader(f))


Door = Callable[[Seams], Awaitable[None]]
EVERY_DOOR = pytest.mark.parametrize(
  "door",
  [
    pytest.param(
      dashboard_convert,
      id="dashboard and v1 convert",
      marks=pytest.mark.xfail(
        condition=_chunk_open("agent.api.20"), reason="api.documents.inbox_convert is at b0b481b9d until agent.api.20 ports the head convert", strict=True
      ),
    ),
    pytest.param(
      privately_paid_create,
      id="privately paid create",
      marks=behind_pin("files", "src/lib/supplier-invoices/create.ts", "the create stores the account the inbox item states"),
    ),
    pytest.param(mcp_approval, id="MCP approval", marks=pytest.mark.needs_stub("api.agent.service.commit_pending_operation")),
  ],
)


async def set_up(s: Seams, card_bankgiro: str | None, extracted: dict[str, Any] = EXTRACTED) -> None:
  """`card_bankgiro`: the supplier card's bankgiro; it pays another one than the invoice states unless they match."""
  # Kontantmetoden: no registration verifikat, so every door stays on the payee.
  card = {"supplier_id": SUPPLIER_ID, "bankgiro": card_bankgiro, "plusgiro": None, "iban": None}
  await stub_registration(s.session, s.company, s.user, settings={"accounting_method": "cash"}, supplier=card)
  item = {"id": ITEM_ID, "company_id": s.company, "user_id": s.user.id, "status": "received", "source": "upload", "extracted_data": extracted}
  await put(s.session, "invoice_inbox_items", item)


async def stored_payee(session: AsyncSession, company: UUID) -> dict[str, Any]:
  [invoice] = await rows(session, "SELECT payee_bankgiro, payee_plusgiro, payee_iban, payee_bic FROM supplier_invoices WHERE company_id = :c", c=company)
  return invoice


async def card(session: AsyncSession) -> dict[str, Any]:
  [supplier] = await rows(session, "SELECT bankgiro, plusgiro, iban, bic FROM suppliers WHERE id = CAST(:id AS uuid)", id=SUPPLIER_ID)
  return supplier


class TestEveryDoorStoresTheAccountTheDocumentStates:
  @EVERY_DOOR
  async def test_a_bankgiro_that_differs_from_the_card_is_stored_on_the_invoice_and_never_written_to_the_card(self, seams: Seams, door: Door) -> None:
    await set_up(seams, "5050-1055")
    await door(seams)
    assert await stored_payee(seams.session, seams.company) == STATED
    assert await card(seams.session) == {"bankgiro": "5050-1055", "plusgiro": None, "iban": None, "bic": None}

  @EVERY_DOOR
  async def test_the_same_account_as_the_card_is_stored_too_and_the_card_only_gains_what_it_lacks(self, seams: Seams, door: Door) -> None:
    await set_up(seams, "9020-0007")
    await door(seams)
    assert await stored_payee(seams.session, seams.company) == STATED
    assert await card(seams.session) == {"bankgiro": "9020-0007", "plusgiro": None, "iban": "SE4550000000058398257466", "bic": "ESSESESS"}

  @EVERY_DOOR
  async def test_an_iban_read_without_the_bankgiro_the_card_pays_is_no_new_account_the_card_takes_it(self, seams: Seams, door: Door) -> None:
    """crm#1220"""
    await set_up(seams, "9020-0007", {"supplier": {"name": "Derome Bygg AB", "iban": "SE45 5000 0000 0583 9825 7466"}})
    await door(seams)
    payee = await stored_payee(seams.session, seams.company)
    assert (payee["payee_bankgiro"], payee["payee_iban"]) == (None, "SE4550000000058398257466")
    assert await card(seams.session) == {"bankgiro": "9020-0007", "plusgiro": None, "iban": "SE4550000000058398257466", "bic": None}
