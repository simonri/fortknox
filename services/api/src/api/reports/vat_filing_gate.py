"""The reverse-charge basis per momssats (src/lib/reports/vat-filing-gate.ts), in part: reports.api.08 ports the rest.
rcBasisAccountRate, RC_BASIS_ACCOUNTS_BY_RATE and rcBasisTotalsByRate are real; withRcBasisGapFindings is a stub (PLAN 4.10),
needed by bookkeeping.api.15 (test_rc_basis_reconcile.py)."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.common.port_stub import PortStub
from api.money import js_round2, round_ore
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


def rc_basis_totals_by_rate(totals: Mapping[str, Mapping[str, Any]], dynamic_vat_accounts: Mapping[str, Any] | None = None) -> dict[str, Decimal]:
  """rcBasisTotalsByRate: the period's reverse-charge basis at each momssats ({r25, r12, r6}), debit minus credit, from the
  per-account {debit, credit} totals: a rate dominated by credit notes comes out negative."""
  dynamic = dynamic_vat_accounts or {}

  def net(account: str) -> Decimal:
    total = totals.get(account)
    return Decimal(str(total["debit"])) - Decimal(str(total["credit"])) if total else Decimal(0)

  own = dynamic.get("explicitAccounts", ())
  result = {key: js_round2(sum((net(a) for a in accounts if a not in own), Decimal(0))) for key, accounts in RC_BASIS_ACCOUNTS_BY_RATE.items()}
  for account, rate in dynamic.get("rcBasisRateByAccount", {}).items():
    if account in totals:
      key = {0.25: "r25", 0.12: "r12"}.get(rate, "r6")
      result[key] = round_ore(result[key] + net(account))
  return result


def with_rc_basis_gap_findings(checks: Sequence[Mapping[str, Any]], gap_scan: Mapping[str, Any], evidence: Mapping[str, Any]) -> list[dict[str, Any]]:
  """withRcBasisGapFindings: the checks with the per-verifikat basis finding added, an ERROR when the per-rate evidence
  ({rutor, rcBasisByRate}) does not hold, a WARNING when it does."""
  raise PortStub("src/lib/reports/vat-filing-gate.ts:withRcBasisGapFindings")


def is_filing_blocked(checks: Iterable[Mapping[str, Any]]) -> bool:
  """isFilingBlocked, the single send gate: whatever claims "all clear" or enables filing reads it over the same findings."""
  return any(check["status"] == "ERROR" for check in checks)
