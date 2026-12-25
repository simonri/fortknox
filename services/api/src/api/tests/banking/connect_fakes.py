"""mcp's half of the Connect round trip while it is a stub (fake_if_stubbed): callConnectorOperation of
src/lib/connect/instance/connector-fetch.ts, with the contract rules the bank feed and payments adapters' cases reach (on a
request the party's organisationsnummer and debtor bank and a redirect signing's return, on a payments answer its required
keys) instead of the whole of packages/connect-contract."""

import asyncio
import json
import re
from typing import Any

import httpx
import pytest
from api.mcp import service as connector
from api.tests.banking.eb_fakes import safe_parse_connector_error
from api.tests.ledger.owner_fakes import fake_if_stubbed

_STATE = {"providerStatus", "status", "messages"}
_PROGRESS = {"state", "challenge", "failureCode"}
_PAYMENTS_ANSWER_KEYS: dict[str, set[str]] = {
  "payments.bank": {"bic", "name", "decoupled", "redirect", "basket", "swedishGiro"},
  "payments.verification": {"status", "validUntil", "providerStatus"},
  "payments.startVerification": {"url"},
  "payments.createPayment": _STATE | {"providerPaymentId", "product", "sentPayeeName"},
  "payments.paymentStatus": _STATE,
  "payments.cancelPayment": {"outcome", "providerStatus"},
  "payments.createBasket": {"providerBasketId"},
  "payments.startSigning": _PROGRESS | {"providerAuthorisationId", "method"},
  "payments.pollSigning": _PROGRESS,
}


def _request_issue(body: dict[str, Any]) -> str | None:
  party = body.get("party")
  if party is not None and not re.fullmatch(r"[0-9]{10}", party["orgNumber"]):
    return "party.orgNumber: organisationsnummer: 10 digits"
  if party is not None and "debtorBic" in party and not re.fullmatch(r"[A-Z0-9]{8}([A-Z0-9]{3})?", party["debtorBic"]):
    return "party.debtorBic: BIC: 8 or 11 characters"
  starts_signing = "providerAuthorisationId" not in body
  if starts_signing and body.get("method") == "redirect" and not (body.get("returnUrl") and body.get("returnState")):
    return "returnUrl: required with method redirect"
  return None


async def call_connector_operation(
  *,
  upstream: dict[str, str],
  operation: str,
  definition: Any,
  body: Any,
  timeout_ms: float,
  company_id: str | None = None,
  connection_handle: str | None = None,
  fetch: Any = None,
) -> Any:
  issue = _request_issue(body)
  if issue is not None:
    raise connector.ConnectorCallError(
      f"Connector {operation}: the request does not match the contract", code="CONNECTOR_REQUEST_INVALID", retryable=False, detail=issue
    )
  try:
    async with asyncio.timeout(timeout_ms / 1000):
      response = await fetch(
        f"{upstream['baseUrl']}{definition['path']}",
        {
          "method": definition["method"],
          "headers": connector.connector_headers(key=upstream["key"], company_id=company_id, json=True),
          "body": json.dumps(body),
          "redirect": "error",
        },
      )
      answer = json.loads(await response.aread())
  except Exception as error:
    raise connector.ConnectorCallError(
      f"Connector {operation}: could not reach the service", code=connector.CONNECTOR_UNREACHABLE_CODE, retryable=True
    ) from error
  if response.is_success:
    if missing := _PAYMENTS_ANSWER_KEYS.get(operation, set()) - answer.keys():
      raise connector.ConnectorCallError(
        f"Connector {operation}: the answer does not match the contract",
        code="CONNECTOR_PROTOCOL_ERROR",
        retryable=False,
        status=response.status_code,
        detail=", ".join(sorted(missing)),
      )
    return answer
  parsed = safe_parse_connector_error(answer)
  envelope = parsed["data"] if parsed["success"] else {}
  retry_after = response.headers.get("retry-after")
  raise connector.ConnectorCallError(
    f"Connector {operation}: {envelope.get('error') or f'answered {response.status_code}'}",
    code=envelope.get("code") or f"HTTP_{response.status_code}",
    retryable=envelope.get("retryable", response.status_code == 429 or response.status_code >= 500),
    detail=envelope.get("detail"),
    status=response.status_code,
    provider_code=answer.get("providerCode"),
    retry_after_seconds=int(retry_after) if retry_after else None,
  )


def fake_connector(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, connector, "call_connector_operation", call_connector_operation)


class Fetch:
  """A service that answers every call alike, and what it was sent."""

  def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
    self.answer = (status, body, headers)
    self.calls: list[tuple[str, dict[str, Any]]] = []

  async def __call__(self, url: str, init: dict[str, Any]) -> httpx.Response:
    self.calls.append((url, init))
    status, body, headers = self.answer
    return httpx.Response(status, json=body, headers=headers)

  @property
  def sent(self) -> Any:
    return json.loads(self.calls[0][1]["body"])
