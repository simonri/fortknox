"""The filing gate of the momsdeklaration (port of src/lib/reports/vat-filing-gate.ts): the one list of findings the banner,
the step counters and "Skicka till Skatteverket" all read.

`run_vat_declaration_checks` compares the period's totals with a tolerance, so a large period can absorb single verifikat
that carry fiktiv moms (2614/2624/2634) without their basbelopp (44xx/45xx). The scan per verifikat (rc_basis_gaps) sees
them, and Skatteverket refuses such a declaration (FK004), so a gap blocks. It only warns when, at each momssats on its
own, the basis booked in the period matches the moms declared: the basbelopp then lies in another verifikat of the period,
and blocking would be a dead end that no correction clears. Only the direct submission is gated, never the manual filing.
"""

import math
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from api.money import js_round2, round_ore, round_ore_double, to_double
from api.reports.vat_declaration_checks import VatDeclarationCheck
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


class RcBasisGapScan(TypedDict):
  """What the scan per verifikat knows. Neither 'pending' nor 'unavailable' is "no gaps", but only a failed scan is told."""

  status: Literal["pending", "unavailable", "scanned"]
  gapCount: NotRequired[int]


class RcGapDowngradeEvidence(TypedDict):
  """The rutor of a declaration and its reverse-charge basis per momssats ({r25, r12, r6}), of the same calculation. A caller
  without it keeps the blocking finding."""

  rutor: Mapping[str, Any]
  rcBasisByRate: Mapping[str, Any]


_RC_BASIS_RUTOR = ("ruta20", "ruta21", "ruta22", "ruta23", "ruta24")
_RC_RUTOR = (*_RC_BASIS_RUTOR, "ruta30", "ruta31", "ruta32")
_RATES = (("r25", "ruta30", 0.25), ("r12", "ruta31", 0.12), ("r6", "ruta32", 0.06))
_EPS = 0.5

_UNRATED_BASIS_POINTER = (
  " Obs: en del av ruta 20-24 kommer från konton som har en momskod för omvänd "
  + "skattskyldighet men ingen Standard moms på 25, 12 eller 6 %, så det basbeloppet kan inte "
  + "knytas till någon fiktiv moms. Välj samma sats som den fiktiva momsen under Standard moms "
  + "på de kontona i kontoplanen (eller ta bort momskoden om kontot inte ska redovisas i ruta 20-24) "
  + "innan du korrigerar."
)


def _finding(status: Literal["ERROR", "WARNING"], message: str) -> VatDeclarationCheck:
  """Under the aggregate check's code: the same defect, and the worklist shows itself for that code."""
  return {"code": "RC_BASIS_MISSING", "status": status, "message": message, "rutor": list(_RC_RUTOR)}


def _subject(gap_count: int) -> str:
  return "1 verifikation" if gap_count == 1 else f"{gap_count} verifikationer"


def rc_basis_gap_advisory_finding(gap_count: int) -> VatDeclarationCheck:
  """rcBasisGapAdvisoryFinding: the gaps of a period whose basis holds per momssats. Still said, since two offsetting mistakes
  balance a period too; correcting the listed verifikat would add the basis a second time (crm#1171)."""
  return _finding(
    "WARNING",
    f"{_subject(gap_count)} i perioden har fiktiv moms (2614/2624/2634) utan eget basbelopp "
    + "på 44xx/45xx. Periodens underlag stämmer per momssats, så basbeloppet finns "
    + "i ett annat verifikat i perioden, till exempel ett rättelseverifikat som lade "
    + "till det i efterhand. Kontrollera att det basbeloppet avser just de här "
    + "inköpen. Stämmer det kan du markera varningen som granskad och lämna in som "
    + "vanligt. Korrigera inte verifikationerna i listan: då räknas basbeloppet två gånger.",
  )


def rc_basis_gap_finding(gap_count: int) -> VatDeclarationCheck:
  """rcBasisGapFinding: the blocking finding of verifikat without their basbelopp."""
  them = "verifikationen" if gap_count == 1 else "verifikationerna"
  return _finding(
    "ERROR",
    f"{_subject(gap_count)} i perioden har fiktiv moms (2614/2624/2634) utan basbelopp "
    + "på 44xx/45xx, så ruta 20-24 är för låga. Vid omvänd skattskyldighet ska "
    + "både beskattningsunderlaget (ruta 20-24) och den fiktiva momsen "
    + "(ruta 30-32) redovisas; Skatteverket avvisar annars med felkod FK004. "
    + f"Korrigera {them} i listan nedan innan du lämnar in.",
  )


def rc_basis_scan_unavailable_finding() -> VatDeclarationCheck:
  """rcBasisScanUnavailableFinding: a scan that failed. An empty list would claim there are no faults, and an ERROR would
  lock the user out of a filing deadline over a network failure."""
  return _finding(
    "WARNING",
    "Kontrollen av enskilda verifikationer kunde inte köras, så vi vet inte "
    + "om någon verifikation har fiktiv moms (2614/2624/2634) utan basbelopp "
    + "på 44xx/45xx. Ladda om sidan för att försöka igen. Om listan nedan "
    + "innehåller verifikationer ska de korrigeras innan du lämnar in.",
  )


def _figures(values: Mapping[str, Any], keys: Iterable[str]) -> list[float] | None:
  """The figures as doubles, or None when one is missing, not a number or not finite: evidence can arrive as JSON."""
  read = [values.get(key) for key in keys]
  if any(isinstance(value, bool) or not isinstance(value, int | float | Decimal) or not math.isfinite(value) for value in read):
    return None
  return [to_double(value) for value in read if value is not None]


def _unrated_rc_basis(evidence: RcGapDowngradeEvidence) -> float:
  """The part of rutor 20-24 bucketed at no momssats: basis on accounts whose momskod reports ruta 20-24 while their
  momssats is none of 25, 12 and 6 %."""
  declared = _figures(evidence["rutor"], _RC_BASIS_RUTOR)
  bucketed = _figures(evidence["rcBasisByRate"], (key for key, _, _ in _RATES))
  return 0.0 if declared is None or bucketed is None else round_ore_double(math.fsum(declared) - math.fsum(bucketed))


def _rc_basis_per_rate_consistent(evidence: RcGapDowngradeEvidence) -> bool:
  """True when, at each momssats separately, the basis matches the moms declared (basbelopp = moms / sats) both ways and no
  moms ruta is negative: a surplus at one sats never vouches for a shortfall at another. Anything unreadable answers False,
  towards the blocking finding."""
  basis = _figures(evidence["rcBasisByRate"], (key for key, _, _ in _RATES))
  moms = _figures(evidence["rutor"], (ruta for _, ruta, _ in _RATES))
  if basis is None or moms is None:
    return False
  return all(m >= -_EPS and abs(b - m / rate) <= _EPS for b, m, (_, _, rate) in zip(basis, moms, _RATES, strict=True))


def _fold_scan(checks: list[VatDeclarationCheck], scan: RcBasisGapScan, evidence: RcGapDowngradeEvidence | None) -> list[VatDeclarationCheck]:
  if scan["status"] == "pending" or any(check["code"] == "RC_BASIS_MISSING" for check in checks):
    return checks
  if scan["status"] == "unavailable":
    return [*checks, rc_basis_scan_unavailable_finding()]
  gap_count = scan.get("gapCount", 0)
  if gap_count <= 0:
    return checks
  # An advisory saying the period's basis holds never stands beside the ERROR that says it does not.
  surplus = any(check["code"] == "RC_OUTPUT_MISSING" for check in checks)
  advisory = evidence is not None and not surplus and _rc_basis_per_rate_consistent(evidence)
  return [*checks, rc_basis_gap_advisory_finding(gap_count) if advisory else rc_basis_gap_finding(gap_count)]


def with_rc_basis_gap_findings(
  checks: Sequence[VatDeclarationCheck], scan: RcBasisGapScan, evidence: RcGapDowngradeEvidence | None = None
) -> list[VatDeclarationCheck]:
  """withRcBasisGapFindings: the checks with the per-verifikat finding added. Basis bucketed at no momssats lifts its ruta past
  the moms while its verifikat stays short, so the two reverse-charge findings would alternate however the ledger is
  corrected: both then point at the account's Standard moms (crm#1096)."""
  findings = _fold_scan(list(checks), scan, evidence)
  if evidence is None or abs(_unrated_rc_basis(evidence)) <= _EPS:
    return findings
  blocking = ("RC_BASIS_MISSING", "RC_OUTPUT_MISSING")
  return [
    {**finding, "message": finding["message"] + _UNRATED_BASIS_POINTER} if finding["status"] == "ERROR" and finding["code"] in blocking else finding
    for finding in findings
  ]


def is_filing_blocked(checks: Iterable[Mapping[str, Any]]) -> bool:
  """isFilingBlocked, the single send gate: whatever claims "all clear" or enables filing reads it over the same findings."""
  return any(check["status"] == "ERROR" for check in checks)
