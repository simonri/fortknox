"""The ledgers onboarding proposes for the ticked bank accounts, against Accounted's
(docs/port/tools/parity/record_import_export_onboarding_ledgers.py)."""

from typing import Any

from api.sie.onboarding_ledgers import allocate_ledgers, ledger_claims


def _proposal(cash_accounts: list[dict[str, Any]], ticked: list[dict[str, Any]], picks: dict[str, str], chart: list[str]) -> dict[str, Any]:
  claims = ledger_claims(cash_accounts, "conn-new")
  return {
    "claims": claims,
    "ledgers": allocate_ledgers(ticked, claims["used"], picks, claims["connected"], chart, claims["holders"]),
    "withoutClaims": allocate_ledgers(ticked, claims["used"], picks),
  }


def test_proposes_what_accounted_proposes(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_proposal, parity_fixture("import_export/onboarding_ledgers.expected.json.gz"))
