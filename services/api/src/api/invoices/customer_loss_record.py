"""Books one kundförlust decision (port of src/lib/customer-loss/record.ts): the voucher through the bookkeeping engine (source_type
customer_loss, source_id = the decision id), then the row and the status through record_invoice_write_off, for the acting person.

The voucher is the accounting record, so an engine refusal (a locked period, an account missing from the chart) stops the whole
decision and reaches the caller as the engine's own typed error. If the row cannot be recorded after the voucher posted, the voucher is
stornoed through the sanctioned path at once: a voucher with no decision behind it would move 1510 or 26xx without the invoice or the
momsdeklaration knowing.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.cancel_orphaned_entry import reverse_orphaned_journal_entry
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.rows import pg_error_code
from api.bookkeeping.service import BookkeepingDatabaseError
from api.invoices.collections_rows import failure_text
from api.invoices.customer_loss_errors import CustomerLossErrorCode, CustomerLossOutcome, refused
from api.invoices.customer_loss_state import CustomerLossState
from api.invoices.customer_loss_write_off import decision_id, is_customer_loss_writer, record_write_off_for

log = structlog.get_logger("customer-loss/record")

type DecisionKind = Literal["doubtful", "reversed_doubtful", "confirmed", "recovered"]


@dataclass(frozen=True, slots=True)
class Decision:
  """BookDecisionParams."""

  state: CustomerLossState
  kind: DecisionKind
  entry_date: str
  description: str
  # None: a konstaterad decision on a never-booked invoice (no voucher).
  lines: Sequence[Mapping[str, Any]] | None
  amount: Decimal
  net: Decimal
  vat: Decimal
  shares: Sequence[Mapping[str, Any]]
  reason: str
  # The acting person: checked as a writer in the company and recorded as decided_by.
  decided_by: Any
  reserve_released: Decimal = Decimal(0)
  evidence_document_id: str | None = None

  @property
  def case_id(self) -> str | None:
    return self.state.latest_case["id"] if self.state.latest_case else None


def next_decision_id(invoice_id: str, rows: Sequence[Mapping[str, Any]], kind: DecisionKind) -> str:
  """The next decision id of a kind: rows of that kind so far, annulled ones included."""
  return decision_id(invoice_id, kind, sum(1 for r in rows if r["kind"] == kind))


def customer_loss_business_event(invoice_id: str, *, entry_date: str, amount: Decimal, vat: Decimal, evidence_document_id: str | None = None) -> dict[str, Any]:
  """A decision's business event for the posting port (sale.customer_loss), dated its verifikat: the invoice is the subject, the amount
  what the decision moves (the reserve, the claim written off or the sum recovered) and the moms the utgående moms it reverses or books
  back. SEK only (the eligibility check refuses another currency). No party: the decision's state carries no customer id, and the
  invoice names the customer. Built only while posting events are on."""
  vat = abs(vat)
  return {
    "kind": "sale.customer_loss",
    "category": None,
    "occurredOn": entry_date,
    "subject": {"type": "invoice", "id": invoice_id},
    "currency": "SEK",
    "amount": abs(amount),
    "amountSek": abs(amount),
    "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": vat}] if vat > 0 else [],
    "evidence": {"document_id": evidence_document_id} if evidence_document_id else {},
    "mappingVersion": mapping_version("customerLoss"),
    "jurisdiction": "SE",
  }


_REFUSED_BY_THE_RECORD: tuple[CustomerLossErrorCode, ...] = (
  "CUSTOMER_LOSS_FORBIDDEN",
  "CUSTOMER_LOSS_INVOICE_NOT_OPEN",
  "CUSTOMER_LOSS_NOT_WRITTEN_OFF",
  "CUSTOMER_LOSS_EVIDENCE_NOT_FOUND",
)


async def book_decision(session: AsyncSession, company_id: Any, user_id: Any, decision: Decision) -> CustomerLossOutcome:
  invoice = decision.state.invoice
  # Checked before anything is booked: a member who is not a viewer.
  if not await is_customer_loss_writer(session, company_id, decision.decided_by):
    return refused("CUSTOMER_LOSS_FORBIDDEN")
  write_off_id = next_decision_id(invoice["id"], decision.state.rows, decision.kind)

  journal_entry_id: str | None = None
  if decision.lines is not None:
    fiscal_period_id = await engine.find_fiscal_period(session, company_id, decision.entry_date)
    if fiscal_period_id is None:
      return refused("CUSTOMER_LOSS_NO_FISCAL_PERIOD", {"entry_date": decision.entry_date})
    try:
      entry = await posting_port.post_journal_entry(
        session,
        company_id,
        user_id,
        event=lambda: customer_loss_business_event(
          invoice["id"],
          entry_date=decision.entry_date,
          amount=decision.amount,
          vat=decision.vat,
          evidence_document_id=decision.evidence_document_id,
        ),
        input_={
          "fiscal_period_id": fiscal_period_id,
          "entry_date": decision.entry_date,
          "description": decision.description,
          "source_type": "customer_loss",
          "source_id": write_off_id,
          "lines": [dict(line) for line in decision.lines],
        },
      )
    except BookkeepingDatabaseError as error:
      if error.pgCode == "23505":
        return refused("CUSTOMER_LOSS_RACE")
      raise
    journal_entry_id = str(entry["id"])

  try:
    recorded = await record_write_off_for(
      session,
      company_id,
      decision.decided_by,
      write_off_id=write_off_id,
      invoice_id=invoice["id"],
      kind=decision.kind,
      entry_date=decision.entry_date,
      amount=decision.amount,
      net_amount=decision.net,
      vat_amount=decision.vat,
      vat_by_rate=decision.shares,
      reserve_released=decision.reserve_released,
      journal_entry_id=journal_entry_id,
      evidence_document_id=decision.evidence_document_id,
      reason=decision.reason,
      case_id=decision.case_id,
      reverses_id=None,
    )
  except (RpcError, DBAPIError) as error:
    message = failure_text(error)
    log.error(  # noqa: TRY400 (a database error's traceback carries the row's values)
      "customer loss decision not recorded after its voucher",
      error=message,
      companyId=str(company_id),
      invoiceId=invoice["id"],
      decisionId=write_off_id,
      kind=decision.kind,
      journalEntryId=journal_entry_id,
      pgCode=error.code if isinstance(error, RpcError) else pg_error_code(error),
    )
    if journal_entry_id:
      await reverse_orphaned_journal_entry(
        session,
        company_id,
        user_id,
        journal_entry_id,
        "Automatiskt återförd: kundförlusten kunde inte registreras på fakturan efter bokföringen",
      )
    for code in _REFUSED_BY_THE_RECORD:
      if code in message:
        return refused(code)
    return refused("CUSTOMER_LOSS_RECORD_FAILED", {"journal_entry_id": journal_entry_id})

  return {
    "ok": True,
    "writeOffId": write_off_id,
    "journalEntryId": journal_entry_id,
    "invoiceStatus": recorded["invoice_status"],
    "amount": decision.amount,
  }
