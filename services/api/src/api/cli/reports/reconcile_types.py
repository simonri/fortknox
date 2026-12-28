"""What reports.script.01 reads and finds, in the shapes scripts/reconcile-reports.ts writes to its JSON files."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.money import round_ore
from api.reports.trial_balance import TrialBalanceRow

ZERO = Decimal(0)

type Check = Literal[
  "ledger_balance",
  "tb_vs_gl",
  "bs_vs_tb",
  "br_vs_bs",
  "is_vs_ledger",
  "rr_vs_is",
  "result_vs_equity",
  "continuity",
  "vat_vs_26xx",
  "entry_outside_year",
  "report_error",
]
type Period = dict[str, Any]
"""A fiscal_periods row, as reconcile_repository reads it."""
type IbEntry = dict[str, Any]
"""A verifikat tagged opening_balance (the IB tool, SIE #IB, the year-end roll-forward)."""


class Finding(TypedDict):
  period_id: str
  period: str
  check: Check
  cause: str
  """Short machine label for the explanation; several per check."""
  amount: Decimal
  """The disagreement in SEK (sign as documented per check)."""
  detail: dict[str, Any]


class CompanyMeta(TypedDict):
  id: str
  name: str
  org_number: str | None
  entity_type: str | None
  archived: bool
  sandbox: bool
  migration_reset_source: bool
  moms_period: str | None
  vat_registered: bool | None
  accounting_method: str | None


class CompanyResult(TypedDict):
  company: CompanyMeta
  periods: list[dict[str, Any]]
  findings: list[Finding]
  ms: int
  requests: int


@dataclass(frozen=True, slots=True)
class Line:
  """One huvudbok line, compacted."""

  account: str
  date: str
  entry_id: str
  source_type: str
  debit: Decimal
  credit: Decimal

  @property
  def net(self) -> Decimal:
    """Credit minus debit."""
    return self.credit - self.debit


@dataclass(slots=True)
class CompanyBooks:
  """One company under reconciliation: what is loaded so far, and what disagreed."""

  company: CompanyMeta
  periods: list[Period]
  ib_entries: list[IbEntry]
  tb_by_period: dict[str, list[TrialBalanceRow]] = field(default_factory=dict)
  lines_by_period: dict[str, list[Line]] = field(default_factory=dict)
  findings: list[Finding] = field(default_factory=list)

  def find(self, period: Period | None, check: Check, cause: str, amount: Decimal, detail: Mapping[str, Any], *, label: str | None = None) -> None:
    self.findings.append(
      {
        "period_id": period["id"] if period else "",
        "period": label if label is not None else period_label(period) if period else "",
        "check": check,
        "cause": cause,
        "amount": round_ore(amount),
        "detail": dict(detail),
      }
    )


def period_label(p: Period) -> str:
  return f"{p['name']} ({p['period_start']}..{p['period_end']})"


def off(amount: Decimal) -> bool:
  return abs(round_ore(amount)) >= Decimal("0.01")


def total(amounts: Any) -> Decimal:
  return sum(amounts, ZERO)
