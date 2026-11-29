"""TS behavior of the mcp-owned connector contract the Peppol connector transport reaches while it is a PortStub in
api.mcp.service (invoicing.api.13):

- packages/connect-contract/src/index.ts `PEPPOL_OPERATIONS[op].response.safeParse` (safe_parse_peppol_operation_response),
  translated schema by schema: zod objects strip unknown keys, `.trim()` trims, a failure lists its issues;
- `connectorErrorSchema.safeParse` is banking's fake (tests/banking/eb_fakes.py);
- src/lib/connect/instance/upstreams.ts peppolConnectorMode with config.ts getConnectorConfig and
  entitlements/own-credentials.ts hasOwnPeppolCredentials, reading the TS's environment names (GNUBOK_CONNECTOR_KEY,
  GNUBOK_CONNECT_URL) from os.environ and the Qvalia keys from the settings, as the TS read process.env.
"""

import os
import re
from collections.abc import Callable
from typing import Any

import pytest
from api.mcp import service as connect
from api.settings import settings
from api.tests.banking.eb_fakes import safe_parse_connector_error
from api.tests.ledger.owner_fakes import fake_if_stubbed

type Check = Callable[[Any, list[Any], list[dict[str, Any]]], Any]

_MISSING = object()


def _issue(issues: list[dict[str, Any]], path: list[Any], message: str) -> object:
  issues.append({"path": path, "message": message})
  return _MISSING


def string(*, trim: bool = False, length: int | None = None, digits: bool = False, min_len: int | None = None, max_len: int | None = None) -> Check:
  def check(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
    if not isinstance(value, str):
      return _issue(issues, path, "Invalid input: expected string")
    out = value.strip() if trim else value
    if length is not None and len(out) != length:
      return _issue(issues, path, f"Too small: expected string to have {length} characters")
    if digits and not re.fullmatch(r"\d+", out):
      return _issue(issues, path, "ISO 6523 ICD scheme: four digits")
    if min_len is not None and len(out) < min_len:
      return _issue(issues, path, "Too small")
    if max_len is not None and len(out) > max_len:
      return _issue(issues, path, "Too big")
    return out

  return check


def nullable(inner: Check) -> Check:
  def check(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
    return None if value is None else inner(value, path, issues)

  return check


def literal(*values: Any) -> Check:
  def check(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
    if any(value is v or (type(value) is type(v) and value == v) for v in values):
      return value
    return _issue(issues, path, f"Invalid option: expected one of {values}")

  return check


def boolean(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
  return value if isinstance(value, bool) else _issue(issues, path, "Invalid input: expected boolean")


def record(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
  return dict(value) if isinstance(value, dict) else _issue(issues, path, "Invalid input: expected record")


def null(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
  return None if value is None else _issue(issues, path, "Invalid input: expected null")


def obj(shape: dict[str, Check]) -> Check:
  def check(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
    if not isinstance(value, dict):
      return _issue(issues, path, "Invalid input: expected object")
    out: dict[str, Any] = {}
    for key, field_check in shape.items():
      parsed = field_check(value.get(key), [*path, key], issues)
      if parsed is not _MISSING:
        out[key] = parsed
    return out

  return check


def array(item: Check) -> Check:
  def check(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
    if not isinstance(value, list):
      return _issue(issues, path, "Invalid input: expected array")
    return [item(v, [*path, i], issues) for i, v in enumerate(value)]

  return check


def discriminated(key: str, branches: dict[Any, Check]) -> Check:
  def check(value: Any, path: list[Any], issues: list[dict[str, Any]]) -> Any:
    if not isinstance(value, dict):
      return _issue(issues, path, "Invalid input: expected object")
    for discriminator, branch in branches.items():
      if value.get(key) is discriminator:
        return branch(value, path, issues)
    return _issue(issues, [*path, key], "Invalid input")

  return check


PARTICIPANT = obj({"scheme": string(length=4, digits=True), "identifier": string(trim=True, min_len=1, max_len=64)})
DOCUMENT_TYPE = literal("Invoice", "CreditNote")
DELIVERY_STATUS = literal(
  "staged",
  "recipient_verified",
  "submitting",
  "retryable_failure",
  "submission_accepted",
  "transport_succeeded",
  "recipient_acknowledged",
  "business_accepted",
  "business_rejected",
  "no_route",
  "failed",
)
S, NS = string(), nullable(string())

RESPONSES: dict[str, Check] = {
  "lookup": discriminated(
    "reachable",
    {
      True: obj(
        {
          "reachable": literal(True),
          "participant": PARTICIPANT,
          "capabilities": array(obj({"documentTypeId": S, "processId": S})),
          "checkedAt": S,
        }
      ),
      False: obj({"reachable": literal(False), "participant": PARTICIPANT, "reasonCode": S, "checkedAt": S}),
    },
  ),
  "submit": obj({"provider": S, "providerSubmissionId": S, "idempotencyKey": S, "tenantReference": S, "acceptedAt": S}),
  "status": array(
    obj(
      {
        "provider": S,
        "providerTenantId": NS,
        "providerSubmissionId": NS,
        "providerEventId": NS,
        "idempotencyKey": NS,
        "eventCode": S,
        "normalizedStatus": DELIVERY_STATUS,
        "isTerminal": boolean,
        "detail": NS,
        "occurredAt": S,
        "rawPayload": record,
        "eventSha256": S,
        "verificationMethod": S,
      }
    )
  ),
  "evidence": array(
    obj(
      {
        "provider": S,
        "evidenceType": S,
        "payload": record,
        "exactDocument": NS,
        "exactDocumentSha256": NS,
        "evidenceSha256": S,
        "retrievedAt": S,
      }
    )
  ),
  "register": obj({"status": literal("registered", "updated"), "participant": PARTICIPANT, "providerAccountReference": NS, "raw": record}),
  "unregister": null,
  "inboundList": array(obj({"provider": S, "providerDocumentId": S, "documentType": DOCUMENT_TYPE, "payload": record, "receivedAt": NS})),
  "inboundXml": obj({"xml": NS}),
}


def safe_parse_peppol_operation_response(operation: str, value: Any) -> dict[str, Any]:
  issues: list[dict[str, Any]] = []
  data = RESPONSES[operation](value, [], issues)
  return {"success": False, "issues": issues} if issues else {"success": True, "data": data}


def _get_connector_config() -> dict[str, str] | None:
  key = (os.environ.get("GNUBOK_CONNECTOR_KEY") or "").strip()
  if not key:
    return None
  base_url = ((os.environ.get("GNUBOK_CONNECT_URL") or "").strip() or "https://connect.accounted.se").rstrip("/")
  return {"key": key, "baseUrl": base_url}


def peppol_connector_mode() -> dict[str, str] | None:
  if settings.QVALIA_API_KEY or settings.QVALIA_PARTNER_REG_NO:
    return None
  cfg = _get_connector_config()
  if cfg is None:
    return None
  return {"baseUrl": f"{cfg['baseUrl']}/api/connect/peppol", "key": cfg["key"]}


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, connect, "safe_parse_connector_error", safe_parse_connector_error)
  fake_if_stubbed(monkeypatch, connect, "safe_parse_peppol_operation_response", safe_parse_peppol_operation_response)
  fake_if_stubbed(monkeypatch, connect, "peppol_connector_mode", peppol_connector_mode)
