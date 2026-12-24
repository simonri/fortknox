"""Port of src/lib/invoices/__tests__/peppol-transport-error-copies.test.ts (4, invoicing.delta.10).

Accounted's production server holds one copy of the transport port per bundler layer, so its error classes answer
`instanceof` by a process-wide mark. A Python process imports api.invoices.peppol_transport once: there is one class and
no mark to keep. What the TS cases protect is kept: the error a registered transport raises is the one every caller
catches, with its code, and nothing else is taken for it.
"""

import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.logger import create_test_logger
from api.invoices import peppol_transport
from api.invoices.peppol_delivery_sync import poll_open_peppol_deliveries
from api.invoices.peppol_transport import PeppolTransportError, get_peppol_transport, is_peppol_transport_error, register_peppol_transport_if_absent
from api.invoices.transports.connector import ConnectorTransportDeps, create_connector_peppol_transport
from api.invoices.transports.qvalia import QvaliaApiError
from api.models.user import User
from api.tests.invoicing import connector_fakes
from api.tests.invoicing.peppol_rows import insert_delivery
from sqlalchemy.ext.asyncio import AsyncSession

UPSTREAM = {"baseUrl": "https://connect.example.se/api/connect/peppol", "key": "gnubok_ck_secret"}

# What the connector service answers when this installation's Peppol budget is spent.
RATE_LIMITED = {"error": "Rate limit reached", "code": "CONNECTOR_RATE_LIMITED", "retryable": True, "detail": "Try again later."}


@pytest.mark.asyncio
async def test_the_error_a_registered_transport_raises_is_the_one_the_delivery_sync_catches_code_and_all(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  connector_fakes.install(monkeypatch)
  monkeypatch.setattr(peppol_transport, "_transports", {})
  asked: list[str] = []

  async def fetch(url: str, init: dict[str, Any]) -> httpx.Response:
    asked.append(url)
    return httpx.Response(429, content=json.dumps(RATE_LIMITED).encode(), headers={"content-type": "application/json"})

  async def company_for(provider_submission_id: str) -> str:
    return str(company)

  registered = register_peppol_transport_if_absent(
    "connector",
    lambda: create_connector_peppol_transport(UPSTREAM, ConnectorTransportDeps(fetch=fetch, company_for=company_for)),  # type: ignore[arg-type]
  )
  # A second init, or a test's fake registered first, is left in place.
  assert register_peppol_transport_if_absent("CONNECTOR", lambda: pytest.fail("built a second transport")) is None

  transport: Any = get_peppol_transport("connector")
  assert transport is not None and transport is registered
  with pytest.raises(PeppolTransportError) as caught:
    await transport.poll_delivery_status("int-1")
  assert is_peppol_transport_error(caught.value)
  assert (caught.value.code, caught.value.retryable, caught.value.detail) == ("CONNECTOR_RATE_LIMITED", True, "Try again later.")

  # The behaviour the check decides: a spent budget stops the pass and defers the rest; read as an unknown failure it
  # would ask about every delivery again and count each one as failed.
  for submission_id in ("int-1", "int-2"):
    await insert_delivery(session, company, user.id, provider="connector", provider_submission_id=submission_id)
  asked.clear()
  result = await poll_open_peppol_deliveries(session, transport, create_test_logger("test", []))
  assert (result.polled, result.failed, result.deferred, result.errors) == (0, 0, 2, [])
  assert len(asked) == 1


def test_a_qvalia_error_is_a_transport_error_and_a_plain_transport_error_is_not_a_qvalia_one() -> None:
  auth = QvaliaApiError("auth", "Qvalia refused the API credentials (401)", http_status=401)
  plain = PeppolTransportError("Connector: busy", retryable=True, code="HTTP_429")
  assert is_peppol_transport_error(auth)
  assert (auth.kind, auth.http_status, auth.retryable) == ("auth", 401, True)
  assert is_peppol_transport_error(plain)
  assert not isinstance(plain, QvaliaApiError)


def test_is_nothing_else_a_plain_error_an_error_with_the_same_name_and_fields_a_plain_object() -> None:
  lookalike = type("PeppolTransportError", (Exception,), {"code": "HTTP_429", "retryable": True, "detail": None})("busy")
  for other in (RuntimeError("busy"), lookalike, {"code": "HTTP_429"}, None):
    assert is_peppol_transport_error(other) is False


def test_the_error_carries_its_documented_fields_and_no_mark() -> None:
  error = PeppolTransportError("Connector: busy", retryable=True, code="HTTP_429", detail="later")
  assert vars(error) == {"message": "Connector: busy", "retryable": True, "detail": "later", "code": "HTTP_429"}
