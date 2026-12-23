"""The momssats of a static reverse-charge basis account (src/lib/reports/vat-filing-gate.ts).

Stub (PLAN 4.10): reports.api.08 ports the file. Needed by bookkeeping.delta.16 (test_vat_entries.py), whose subject
vat-entries.ts reads it at f55bc8614. rcBasisAccountRate and RC_BASIS_ACCOUNTS_BY_RATE copied verbatim as owner-module
values (RULINGS 1) by bookkeeping.delta.19, which replays reverse charge through costAccountRcBasisRate
(stubs/bookkeeping.csv). rcBasisTotalsByRate and withRcBasisGapFindings are needed by bookkeeping.api.15
(test_rc_basis_reconcile.py).
"""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub
from api.vat.moms_box_mapping import reverse_charge_basis_accounts

RC_BASIS_ACCOUNTS_BY_RATE: dict[str, tuple[str, ...]] = {
  "r25": tuple(reverse_charge_basis_accounts(0.25)),
  "r12": tuple(reverse_charge_basis_accounts(0.12)),
  "r6": tuple(reverse_charge_basis_accounts(0.06)),
}


def rc_basis_account_rate(account: str) -> float | None:
  """rcBasisAccountRate: the momssats a static basis account books its basis at (4531 is 25 %), 0.25, 0.12 or 0.06;
  None for any other account."""
  if account in RC_BASIS_ACCOUNTS_BY_RATE["r25"]:
    return 0.25
  if account in RC_BASIS_ACCOUNTS_BY_RATE["r12"]:
    return 0.12
  if account in RC_BASIS_ACCOUNTS_BY_RATE["r6"]:
    return 0.06
  return None


def rc_basis_totals_by_rate(totals: Mapping[str, Mapping[str, Any]], dynamic_vat_accounts: Mapping[str, Any]) -> dict[str, Any]:
  """rcBasisTotalsByRate: the period's reverse-charge basis at each momssats ({r25, r12, r6}), from the per-account
  {debit, credit} totals."""
  raise PortStub("src/lib/reports/vat-filing-gate.ts:rcBasisTotalsByRate")


def with_rc_basis_gap_findings(checks: Sequence[Mapping[str, Any]], gap_scan: Mapping[str, Any], evidence: Mapping[str, Any]) -> list[dict[str, Any]]:
  """withRcBasisGapFindings: the checks with the per-verifikat basis finding added, an ERROR when the per-rate evidence
  ({rutor, rcBasisByRate}) does not hold, a WARNING when it does."""
  raise PortStub("src/lib/reports/vat-filing-gate.ts:withRcBasisGapFindings")
