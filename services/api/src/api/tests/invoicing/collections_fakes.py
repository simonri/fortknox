"""What the collections cases share: the contract's own fixtures (packages/connect-contract/src/__tests__/fixtures.ts, recorded by
docs/port/tools/parity/record_invoicing_collections.py) and mcp's half of the Connect round trip while it is a PortStub:
callConnectorOperation of src/lib/connect/instance/connector-fetch.ts over the ported collections and delivery contracts."""

import asyncio
import gzip
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from api.common import fetch as fetch_module
from api.mcp import connect_collections_contract as contract
from api.mcp import connect_delivery_contract as delivery
from api.mcp import service as connect
from api.mcp.connect_catalogue_contract import CATALOGUE_OPERATIONS, safe_parse_catalogue_response
from api.money import to_double
from api.tests.banking.eb_fakes import safe_parse_connector_error
from api.tests.ledger.owner_fakes import fake_if_stubbed

_PARITY = Path(__file__).parents[1] / "parity/invoicing"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _recorded(name: str) -> dict[str, dict[str, Any]]:
  return json.loads(gzip.decompress((_PARITY / f"{name}.expected.json.gz").read_bytes()))["cases"][0]["result"]


CONNECT_FIXTURES = _recorded("collections_connect_fixtures")
DELIVERY_FIXTURES = _recorded("delivery_connect_fixtures")


def _issues(error: Any) -> str:
  return "; ".join(f"{'.'.join(str(p) for p in i.path)}: {i.message}" for i in error.issues[:3])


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
  def fail(what: str, code: str, *, retryable: bool = False, **extra: Any) -> connect.ConnectorCallError:
    return connect.ConnectorCallError(f"Connector {operation}: {what}", code=code, retryable=retryable, **extra)

  url = urlsplit(upstream["baseUrl"])
  if url.scheme != "https" and not (url.scheme == "http" and url.hostname in _LOOPBACK_HOSTS):
    raise fail("the service URL must be https", "CONNECTOR_INSECURE_URL")
  if definition["company"] and not company_id:
    raise fail("a company is required", "CONNECTOR_COMPANY_MISSING")
  if operation == "catalogue.list":
    return await _read_catalogue(upstream, definition, body, fetch, fail)
  family, _, member = operation.partition(".")
  name: Any = member
  safe_parse: Any = delivery.safe_parse_delivery if family == "delivery" else contract.safe_parse_collections
  assert definition is (delivery.DELIVERY_OPERATIONS if family == "delivery" else contract.COLLECTIONS_OPERATIONS)[name]
  request = safe_parse(name, "request", body)
  if not request.success:
    raise fail("the request does not match the contract", connect.CONNECTOR_REQUEST_INVALID_CODE, detail=_issues(request.error))
  headers = connect.connector_headers(
    key=upstream["key"], company_id=company_id if definition["company"] else None, connection_handle=connection_handle, json=True
  )
  try:
    async with asyncio.timeout(timeout_ms / 1000):
      response = await fetch(
        f"{upstream['baseUrl']}{definition['path']}",
        {"method": definition["method"], "headers": headers, "body": json.dumps(request.data, default=to_double), "redirect": "error"},
      )
      answer = json.loads(await response.aread() or b"null")
  except Exception as error:
    raise fail("could not reach the service", connect.CONNECTOR_UNREACHABLE_CODE, retryable=True) from error
  if not response.is_success:
    parsed = safe_parse_connector_error(answer)
    envelope = parsed["data"] if parsed["success"] else {}
    raise fail(
      envelope.get("error") or f"answered {response.status_code}",
      envelope.get("code") or f"HTTP_{response.status_code}",
      retryable=envelope.get("retryable", response.status_code == 429 or response.status_code >= 500),
      detail=envelope.get("detail"),
      status=response.status_code,
    )
  result = safe_parse(name, "response", answer)
  if not result.success:
    raise fail("unexpected response shape", "CONNECTOR_PROTOCOL_ERROR", detail=_issues(result.error), status=response.status_code)
  return result.data


async def _read_catalogue(upstream: dict[str, str], definition: Any, body: Any, fetch: Any, fail: Any) -> Any:
  """The catalogue's key-wide read: no company, no body."""
  assert (definition, body) == (CATALOGUE_OPERATIONS["list"], None)
  try:
    response = await (fetch or fetch_module.fetch)(
      f"{upstream['baseUrl']}{definition['path']}",
      {"method": definition["method"], "headers": connect.connector_headers(key=upstream["key"]), "redirect": "error"},
    )
    answer = json.loads(await response.aread() or b"null")
  except Exception as error:
    raise fail("could not reach the service", connect.CONNECTOR_UNREACHABLE_CODE, retryable=True) from error
  result = safe_parse_catalogue_response(answer)
  if not response.is_success or not result.success:
    raise fail("unexpected response shape", "CONNECTOR_PROTOCOL_ERROR", status=response.status_code)
  return result.data


# packages/connect-contract/src/__tests__/fixtures.ts providerProfile, collectionsFeatures, deliveryFeatures, catalogueResponse
PROVIDER_PROFILE: dict[str, Any] = {
  "ref": "acme-inkasso",
  "displayName": "Acme Inkasso",
  "legalName": "Acme Inkasso AB",
  "orgNumber": "5569999999",
  "country": "SE",
  "termsUrl": "https://acme-inkasso.example.com/villkor",
  "termsVersion": "2026-10-01",
  "privacyUrl": "https://acme-inkasso.example.com/integritet",
  "dpaUrl": None,
  "dpaVersion": None,
  "portalUrl": "https://portal.acme-inkasso.example.com",
  "supportUrl": None,
  "termsSummarySv": "Ingen bindningstid, en månads uppsägning.",
  "feeSummarySv": "Inkassobolaget behåller lagstadgade avgifter och dröjsmålsränta.",
}
COLLECTIONS_FEATURES: dict[str, Any] = {
  "startSteps": ["reminder", "collection"],
  "withdrawFreeDays": None,
  "currencies": ["SEK"],
  "debtorCountries": ["SE"],
  "privateDebtors": True,
  "minimumAmount": 100,
  "settlementIsVatInvoice": False,
  "stepApprovalAction": False,
}
DELIVERY_FEATURES: dict[str, Any] = {
  "methods": ["post", "kivra", "einvoice_bank"],
  "payeeModes": ["creditor"],
  "followUp": "optional",
  "maxDocumentChars": 3_500_000,
}
CATALOGUE_RESPONSE: dict[str, Any] = {
  "entries": [
    {"capability": "collections", "provider": PROVIDER_PROFILE, "features": COLLECTIONS_FEATURES},
    {"capability": "delivery", "provider": PROVIDER_PROFILE, "features": DELIVERY_FEATURES},
  ],
  "serverTime": "2026-10-04T08:00:00.000Z",
}


def fake_connector(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, connect, "call_connector_operation", call_connector_operation)
