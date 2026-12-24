"""The kundförlust decisions on a customer invoice (port of src/lib/customer-loss/, invoicing.api.20).

Stubs (PLAN 4.10): invoicing owns the port. The past-due doors test (platform.delta.03) needs the menu rule, the öre
pg suites (parties.tests.02) the plans, the voucher lines and the RPC.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


@dataclass(frozen=True, slots=True)
class CustomerLossState:
  """What a kundförlust decision rests on for one invoice (state.ts CustomerLossState)."""

  invoice: Mapping[str, Any]
  accounting_method: str
  booked: bool
  receivable_account: str
  open_vat: Mapping[str, Decimal]
  basis: Decimal
  ore_rounding: Decimal
  to_pay_rounding: Decimal | None
  rows: Sequence[Mapping[str, Any]]
  reserve: Decimal
  confirmed: Mapping[str, Any] | None
  latest_case: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class ConfirmedPlan:
  """confirmed.ts ConfirmedPlan; each share is a VatShare {account, rate, vat, base}, `lines` None without a voucher."""

  amount: Decimal
  net: Decimal
  vat: Decimal
  shares: Sequence[Mapping[str, Any]]
  reserve_released: Decimal
  lines: Sequence[Mapping[str, Any]] | None


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
  """recovered.ts RecoveryPlan: `amount` is taken off the written-off claim, `received` is the money that came in."""

  amount: Decimal
  received: Decimal
  net: Decimal
  vat: Decimal
  shares: Sequence[Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class RecoveryRefused:
  """planRecovery's `{ ok: false, left }`: more than the claim has left."""

  left: Decimal


def customer_loss_menu_visible(invoice: Mapping[str, Any], latest_case: Mapping[str, Any] | None, today: str) -> bool:
  """Whether the kundförlust menu shows for this invoice: a real, owed SEK invoice past its due date, with no open
  case."""
  raise PortStub("src/lib/customer-loss/eligibility.ts:customerLossMenuVisible")


async def load_customer_loss_state(session: AsyncSession, company_id: UUID, invoice_id: UUID) -> CustomerLossState | None:
  """The invoice, its posted voucher and credit notes, its decisions and its latest collection case; None when the
  company has no such invoice (CUSTOMER_LOSS_INVOICE_NOT_FOUND)."""
  raise PortStub("src/lib/customer-loss/state.ts:loadCustomerLossState")


def open_claim_refusal(state: CustomerLossState) -> str | None:
  """The code that refuses a decision on the invoice's open claim, or None."""
  raise PortStub("src/lib/customer-loss/eligibility.ts:openClaimRefusal")


def plan_confirmed(state: CustomerLossState) -> ConfirmedPlan:
  """What a konstaterad decision books for a claim that passed open_claim_refusal()."""
  raise PortStub("src/lib/customer-loss/confirmed.ts:planConfirmed")


def plan_recovery(confirmed: Mapping[str, Any], state: CustomerLossState, received_amount: Decimal) -> RecoveryPlan | RecoveryRefused:
  """What a recovery of `received_amount` books on the written-off claim, or what is left of it."""
  raise PortStub("src/lib/customer-loss/recovered.ts:planRecovery")


def recovery_lines(plan: RecoveryPlan, *, payment_account: str, tag: str) -> list[dict[str, Any]]:
  """Dr the payment account / Cr 3950 and the output VAT accounts, the öre between them on 3740."""
  raise PortStub("src/lib/customer-loss/amounts.ts:recoveryLines")


async def record_invoice_write_off(
  session: AsyncSession,
  write_off_id: UUID,
  company_id: UUID,
  invoice_id: UUID,
  kind: str,
  entry_date: date,
  amount: Decimal,
  net_amount: Decimal,
  vat_amount: Decimal,
  vat_by_rate: Sequence[Mapping[str, Any]],
  reserve_released: Decimal,
  journal_entry_id: UUID | None,
  evidence_document_id: UUID | None,
  reason: str,
  case_id: UUID | None,
  reverses_id: UUID | None,
  decided_by: UUID,
) -> dict[str, Any]:
  """The `record_invoice_write_off(...)` RPC (db_objects: invoicing, python_service): checks the decision against its
  posted voucher, records it in invoice_write_offs and sets the invoice's status; answers with `invoice_status`."""
  raise PortStub("function:record_invoice_write_off")


async def record_confirmed_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any]:
  """recordConfirmedLoss({invoiceId, entryDate, reason, decidedBy, evidenceDocumentId}): a CustomerLossOutcome, `{ok: True,
  writeOffId, journalEntryId, invoiceStatus, amount}` or `{ok: False, code, details?}`."""
  raise PortStub("src/lib/customer-loss/confirmed.ts:recordConfirmedLoss")


async def record_recovered_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any]:
  """recordRecoveredLoss({invoiceId, entryDate, reason, decidedBy, amount, paymentAccount}): a CustomerLossOutcome."""
  raise PortStub("src/lib/customer-loss/recovered.ts:recordRecoveredLoss")


def build_customer_loss_view(state: CustomerLossState, *, enabled: bool, today: str) -> dict[str, Any]:
  """buildCustomerLossView: what the invoice page shows and offers for the invoice's kundförlust decisions."""
  raise PortStub("src/lib/customer-loss/view.ts:buildCustomerLossView")
