"""Owner values banking.api.03 copied into later modules' packages (stubs/banking.csv), pinned to the TS (RULINGS
ruling 1)."""

from api.mcp.service import CONNECTOR_COMPANY_HEADER
from api.reconciliation.service import DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD


def test_connector_company_header_matches_upstreams_ts() -> None:
  # src/lib/connect/instance/upstreams.ts: export const CONNECTOR_COMPANY_HEADER = 'X-Connector-Company'
  assert CONNECTOR_COMPANY_HEADER == "X-Connector-Company"


def test_default_unattended_confidence_threshold_matches_bank_reconciliation_ts() -> None:
  # src/lib/reconciliation/bank-reconciliation.ts: export const DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD = 0.9
  assert DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD == 0.9
