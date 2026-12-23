"""Port of src/lib/invoices/__tests__/peppol-delivery.test.ts's preview group (6): staging refuses a draft preview
(accounted#44). The stage RPC is a recorder, as the TS's was; sha256_hex is pinned by the send route's staged rows."""

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.invoices.peppol_delivery import stage_peppol_delivery, stage_peppol_delivery_as_actor
from api.peppol import service as peppol_service
from api.tests.invoicing.test_peppol_bis_billing import generate, make_valid_input

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("stage", [stage_peppol_delivery, stage_peppol_delivery_as_actor])]


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
  recorder = AsyncMock(return_value={"id": "delivery-1"})
  monkeypatch.setattr(peppol_service, "stage_peppol_delivery_as_actor", recorder)
  return recorder


def document(number: str | None, *, preview: bool) -> dict[str, Any]:
  case = make_valid_input()
  case["invoice"]["invoice_number"] = number
  generated = generate(case, preview=preview)
  assert generated["ok"] is True, generated
  return generated


async def test_refuses_the_preview_document_before_any_delivery_row_is_written(stage: Any, rpc: AsyncMock) -> None:
  with pytest.raises(RuntimeError, match="A Peppol draft preview cannot be staged for delivery"):
    await stage(None, uuid4(), "invoice-1", uuid4(), document(None, preview=True))
  rpc.assert_not_called()


async def test_refuses_preview_xml_even_when_the_flag_was_lost_on_the_way(stage: Any, rpc: AsyncMock) -> None:
  stripped = {k: v for k, v in document(None, preview=True).items() if k != "preview"}
  with pytest.raises(RuntimeError, match="A Peppol draft preview cannot be staged for delivery"):
    await stage(None, uuid4(), "invoice-1", uuid4(), stripped)
  rpc.assert_not_called()


async def test_stages_the_real_document_of_a_numbered_invoice(stage: Any, rpc: AsyncMock) -> None:
  real = document("F-2026-42", preview=False)
  assert await stage(None, uuid4(), "invoice-1", uuid4(), real) == {"id": "delivery-1"}
  sent = rpc.call_args.kwargs
  assert (sent["xml_payload"], sent["filename"]) == (real["xml"], "peppol-invoice-F-2026-42.xml")
