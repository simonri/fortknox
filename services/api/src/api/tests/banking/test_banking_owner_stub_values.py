"""Owner values banking copied into later modules' packages (stubs/banking.csv), pinned to the TS (RULINGS
ruling 1)."""

from api.mcp.service import (
  AIS_OPERATIONS,
  CONNECTOR_COMPANY_HEADER,
  CONNECTOR_UNREACHABLE_CODE,
  CONTRACT_VERSION,
  PAYMENTS_OPERATIONS,
  PAYMENTS_WRITE_OPERATIONS,
  ConnectorCallError,
  connector_headers,
)
from api.reconciliation.service import DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD


def test_connector_company_header_matches_upstreams_ts() -> None:
  # src/lib/connect/instance/upstreams.ts: export const CONNECTOR_COMPANY_HEADER = 'X-Connector-Company'
  assert CONNECTOR_COMPANY_HEADER == "X-Connector-Company"


def test_connector_headers_match_connector_fetch_ts() -> None:
  # packages/connect-contract/src/index.ts: export const CONTRACT_VERSION = '2026-10-17'
  assert CONTRACT_VERSION == "2026-10-17"
  # src/lib/connect/instance/__tests__/connector-fetch.test.ts, describe('connectorHeaders')
  assert connector_headers(key="k") == {"Authorization": "Bearer k", "X-Connect-Contract-Version": CONTRACT_VERSION}
  assert connector_headers(key="k", company_id="co-1", connection_handle="h-1", json=True) == {
    "Authorization": "Bearer k",
    "X-Connect-Contract-Version": CONTRACT_VERSION,
    "Content-Type": "application/json",
    "Accept": "application/json",
    "X-Connector-Company": "co-1",
    "X-Connector-Connection": "h-1",
  }


def test_default_unattended_confidence_threshold_matches_bank_reconciliation_ts() -> None:
  # src/lib/reconciliation/bank-reconciliation.ts: export const DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD = 0.9
  assert DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD == 0.9


def test_ais_operations_match_the_connect_contract() -> None:
  # packages/connect-contract/src/index.ts AIS_OPERATIONS, every one a company operation
  assert {name: f"{op['method']} {op['path']}" for name, op in AIS_OPERATIONS.items()} == {
    "banks": "POST /banks",
    "bank": "POST /bank",
    "createConsent": "POST /consents",
    "startConsentSigning": "POST /consents/signings",
    "pollConsentSigning": "POST /consents/signings/poll",
    "consentStatus": "POST /consents/status",
    "accounts": "POST /accounts",
    "balances": "POST /accounts/balances",
    "syncTransactions": "POST /sync",
    "revokeConsent": "POST /consents/revoke",
  }
  assert all(op["company"] for op in AIS_OPERATIONS.values())


def test_payments_operations_match_the_connect_contract() -> None:
  # packages/connect-contract/src/index.ts PAYMENTS_OPERATIONS and PAYMENTS_WRITE_OPERATIONS, every one a company operation
  assert {name: f"{op['method']} {op['path']}" for name, op in PAYMENTS_OPERATIONS.items()} == {
    "bank": "POST /bank",
    "verification": "POST /verification",
    "startVerification": "POST /verification/start",
    "createPayment": "POST /payments",
    "paymentStatus": "POST /payments/status",
    "cancelPayment": "POST /payments/cancel",
    "createBasket": "POST /baskets",
    "basketStatus": "POST /baskets/status",
    "startSigning": "POST /signings",
    "pollSigning": "POST /signings/poll",
    "lookupCreditor": "POST /creditor-lookup",
    "lookupGiroNumbers": "POST /giro-numbers",
  }
  assert all(op["company"] for op in PAYMENTS_OPERATIONS.values())
  assert PAYMENTS_WRITE_OPERATIONS == {"createPayment", "cancelPayment", "createBasket", "startSigning"}


def test_connector_call_error_matches_connector_error_ts() -> None:
  assert CONNECTOR_UNREACHABLE_CODE == "CONNECTOR_UNREACHABLE"
  error = ConnectorCallError("down", code="HTTP_502", retryable=True)
  assert (str(error), error.code, error.retryable) == ("down", "HTTP_502", True)
  assert (error.detail, error.status, error.provider_code, error.retry_after_seconds) == (None, None, None, None)
