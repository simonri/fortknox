"""Owner values banking copied into later modules' packages (stubs/banking.csv), pinned to the TS (RULINGS
ruling 1)."""

from api.mcp.service import CONNECTOR_COMPANY_HEADER, CONTRACT_VERSION, connector_headers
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
