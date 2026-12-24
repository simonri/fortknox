"""The momsredovisning proposal (src/lib/reports/vat-settlement.ts, reports.api.09).

Stub (PLAN 4.10): reports owns the port. The unexplained VAT check (reconciliation.api.06) needed the accounts, the
proposal's shape and its pure readers, ported ahead whole; the proposal itself raises until reports.api.09.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.common.port_stub import PortStub
from api.models.bookkeeping import FiscalPeriod
from api.money import round_ore
from api.reports.period_dates import PeriodType
from api.reports.vat_settlement_match import PeriodVatBalance

# Redovisningskonto för moms (2650): net VAT to pay (credit).
VAT_SETTLEMENT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "vat_settlement")
# Momsfordran (1650): net VAT refund (debit).
VAT_REFUND_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "vat_receivable")
# Öres- och kronutjämning (3740): absorbs the filed whole-krona truncation gap.
VAT_ROUNDING_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "rounding")

NET_LINE_ACCOUNTS = frozenset({VAT_SETTLEMENT_ACCOUNT, VAT_REFUND_ACCOUNT, VAT_ROUNDING_ACCOUNT})


class VatSettlementProposalLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: NotRequired[str]


class LateSettlement(TypedDict):
  cleared: Decimal
  net: Decimal
  via: Literal["net_account", "tax_account"]


class VatSettlementExistingEntry(TypedDict):
  """A settlement entry already booked (or drafted) for the period, tagged, detected by shape or tied to it by amount."""

  id: str
  status: str
  entry_date: str
  source_type: str | None
  voucher_series: str | None
  voucher_number: int | None
  # Set on a posted momsredovisning dated after the period that settles it by amount.
  late_settlement: NotRequired[LateSettlement]


type VatSettlementDateReason = Literal["period_closed", "period_locked", "company_lock_date"]


class VatSettlementPeriod(TypedDict):
  type: PeriodType
  year: int
  period: int
  start: str
  end: str


class VatSettlementProposal(TypedDict):
  period: VatSettlementPeriod
  # Swedish period label, "Kvartal 1 2026".
  period_label: str
  # The period's last day when the books accept it, otherwise the first open date after it.
  entry_date: str
  entry_date_reason: VatSettlementDateReason | None
  description: str
  # The verifikat that settles the period; with partly_settled, only what its posted momsredovisningar left.
  lines: list[VatSettlementProposalLine]
  # Ruta 49 as filed (whole kronor, positive = att betala).
  filed_net: Decimal
  # Signed öre gap balanced on 3740 (positive = credited).
  rounding_amount: Decimal
  is_empty: bool
  partly_settled: bool
  # Newest first.
  existing_entries: list[VatSettlementExistingEntry]


def posted_vat_settlements(entries: Sequence[VatSettlementExistingEntry] | None) -> list[VatSettlementExistingEntry]:
  """postedVatSettlements: every posted settlement, in order. Each one gates re-booking on its own (#3646)."""
  return [e for e in entries or () if e["status"] == "posted"]


def find_posted_vat_settlement(entries: Sequence[VatSettlementExistingEntry] | None) -> VatSettlementExistingEntry | None:
  """findPostedVatSettlement: the posted settlement that gates re-booking, the latest one."""
  return next(iter(posted_vat_settlements(entries)), None)


def find_draft_vat_settlement(entries: Sequence[VatSettlementExistingEntry] | None) -> VatSettlementExistingEntry | None:
  """findDraftVatSettlement: the draft settlement, ignored when a posted one already exists."""
  if find_posted_vat_settlement(entries):
    return None
  return next((e for e in entries or () if e["status"] == "draft"), None)


def proposal_balance(proposal: VatSettlementProposal) -> PeriodVatBalance:
  """proposalBalance: the period's VAT as the proposal clears it (its clearing lines, debit minus credit, at exact öre)
  and ruta 49 as filed."""
  cleared = sum(
    (round_ore(line["debit_amount"] - line["credit_amount"]) for line in proposal["lines"] if line["account_number"] not in NET_LINE_ACCOUNTS),
    Decimal(0),
  )
  return {"cleared": round_ore(cleared), "filed_net": proposal["filed_net"]}


async def build_vat_settlement_proposal(
  session: AsyncSession, company_id: UUID | str, period_type: PeriodType, year: int, period: int, *, fiscal_period_id: UUID | str | None = None
) -> VatSettlementProposal:
  """buildVatSettlementProposal: the period's momsredovisning as the momsdeklaration page proposes it."""
  raise PortStub("src/lib/reports/vat-settlement.ts:buildVatSettlementProposal")


class PeriodRange(TypedDict):
  type: PeriodType
  start: str
  end: str


async def vat_period_holding(session: AsyncSession, company_id: UUID | str, period_type: PeriodType, day: str) -> PeriodRange:
  """vatPeriodHolding: the momsperiod of the same cadence that holds a date: its calendar month or quarter, or for helårsmoms the
  räkenskapsår (the fiscal period covering it, the calendar year when none does). Ported ahead by vat.api.02
  (api.vat.voucher_vat_impact)."""
  from api.vat.filing_record import vat_filing_period_range

  if period_type == "yearly":
    held = date.fromisoformat(day)
    year_of_date = (
      await session.execute(
        select(FiscalPeriod.period_start, FiscalPeriod.period_end)
        .where(FiscalPeriod.company_id == UUID(str(company_id)), FiscalPeriod.period_start <= held, FiscalPeriod.period_end >= held)
        .limit(1)
      )
    ).one_or_none()
    if year_of_date is not None:
      return {"type": period_type, "start": year_of_date.period_start.isoformat(), "end": year_of_date.period_end.isoformat()}
  month = int(day[5:7])
  period = month if period_type == "monthly" else (month + 2) // 3 if period_type == "quarterly" else 1
  span = vat_filing_period_range(period_type, int(day[:4]), period, 12)
  return {"type": period_type, "start": span["start"], "end": span["end"]}
