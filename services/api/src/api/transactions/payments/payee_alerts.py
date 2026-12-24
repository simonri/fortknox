"""Changed supplier bank details, from the invoice's arrival to its payment (src/lib/payments/payee-alerts.ts).

The rules are pure (payee_change); this module reads what they need and records what a person decided:

  - assess_registered_payee (payee_registration): every supplier invoice create path asks it, after it read what the document
    states and before it touches the supplier card. An invoice that alerts never backfills the card: the backfill fills columns
    the card lacks, and a new bankgiro on a card that pays a plusgiro would silently become the card's payment account.
  - load_payee_holds: what holds a payment back, for the payment file, the bank payment preparation, the worklist and the lists.
    Derived every time from the invoice, the card and the decisions, never stored, so an edited card, a later invoice and every
    create path agree.
  - decide_supplier_payee: a person's confirmation or rejection, kept in supplier_payee_confirmations per supplier and account, so
    one confirmation covers every later invoice with the same account.

Nothing here pays or blocks by itself: batch_eligibility turns a hold into the exclusion reasons payee_unconfirmed and
payee_rejected.

A PayeeAlertState is `{"alert", "decision", "hold", "stated_key", "card_key"}`.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.bookkeeping.rows import pg_value
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.invoices.service import OperationOutcome
from api.transactions.operation_context import OperationContext
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES
from api.transactions.payments.payee_change import (
  PayeeAlert,
  PayeeChangeKind,
  PayeeDecision,
  PayeeHold,
  card_columns_for_key,
  classify_payee_change,
  payee_alert_for,
  payee_hold_for,
  payee_key_label,
)

_SUPPLIER_IDS = bindparam("supplier_ids", type_=ARRAY(PG_UUID(as_uuid=False)))

_DECISIONS = text("""
  SELECT DISTINCT ON (supplier_id, payee_key) supplier_id::text AS supplier_id, payee_key, decision
  FROM supplier_payee_confirmations
  WHERE company_id = :c AND supplier_id = ANY(:supplier_ids)
  ORDER BY supplier_id, payee_key, decided_at DESC
""").bindparams(_SUPPLIER_IDS)

# An invoice the company has paid in whole or in part: the supplier has been paid somewhere before.
_PAID = text("""
  SELECT id::text AS id, supplier_id::text AS supplier_id FROM supplier_invoices
  WHERE company_id = :c AND supplier_id = ANY(:supplier_ids) AND status IN ('paid', 'partially_paid') AND is_credit_note = false
  LIMIT 1000
""").bindparams(_SUPPLIER_IDS)

_CARD_COLUMNS = ("bankgiro", "plusgiro", "bank_account", "clearing_number", "account_number", "iban")
"""CARD_PAYEE_COLUMNS: the supplier card columns the rules read."""

_INVOICE_WITH_CARD = """
  SELECT i.id::text AS id, i.supplier_id::text AS supplier_id, i.supplier_invoice_number, i.arrival_number,
         i.due_date::text AS due_date, i.status, i.is_credit_note, i.remaining_amount,
         i.payee_bankgiro, i.payee_plusgiro, i.payee_clearing, i.payee_account, i.payee_iban,
         s.name AS supplier_name, s.bankgiro, s.plusgiro, s.bank_account, s.clearing_number, s.account_number, s.iban
  FROM supplier_invoices i LEFT JOIN suppliers s ON s.id = i.supplier_id AND s.company_id = i.company_id
"""

_UNPAID_WITH_PAYEE = text(f"""{_INVOICE_WITH_CARD}
  WHERE i.company_id = :c AND i.status = ANY(:payable) AND i.is_credit_note = false AND i.remaining_amount > 0
    AND (i.payee_bankgiro IS NOT NULL OR i.payee_plusgiro IS NOT NULL OR i.payee_account IS NOT NULL OR i.payee_iban IS NOT NULL)
  ORDER BY i.due_date
  LIMIT :cap
""")

_ONE_INVOICE = text(f"{_INVOICE_WITH_CARD} WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c")

_CARD = text(f"SELECT {', '.join(_CARD_COLUMNS)} FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = :c")

_LAST_DECISION = text("""
  SELECT decision, decided_at, note FROM supplier_payee_confirmations
  WHERE company_id = :c AND supplier_id = CAST(:s AS uuid) AND payee_key = :key
  ORDER BY decided_at DESC
  LIMIT 1
""")

_INSERT_DECISION = """
  INSERT INTO supplier_payee_confirmations
    (company_id, supplier_id, payee_key, decision, decided_by, source_supplier_invoice_id, note, supplier_card_updated)
  VALUES (:c, CAST(:s AS uuid), :key, :decision, :by, CAST(:invoice AS uuid), :note, :card_updated)
"""


async def _load_decisions(session: AsyncSession, company_id: UUID | str, supplier_ids: Sequence[str]) -> dict[tuple[str, str], PayeeDecision]:
  """The latest decision per supplier and account."""
  if not supplier_ids:
    return {}
  rows = await session.execute(_DECISIONS, {"c": company_id, "supplier_ids": list(supplier_ids)})
  return {(row.supplier_id, row.payee_key): row.decision for row in rows}


async def load_paid_suppliers(session: AsyncSession, company_id: UUID | str, supplier_ids: Sequence[str], exclude_invoice_ids: Collection[str]) -> set[str]:
  """Suppliers with a paid invoice other than the ones asked about."""
  if not supplier_ids:
    return set()
  rows = await session.execute(_PAID, {"c": company_id, "supplier_ids": list(supplier_ids)})
  return {row.supplier_id for row in rows if row.id not in exclude_invoice_ids}


async def load_payee_holds(
  session: AsyncSession, company_id: UUID | str, invoices: Sequence[Mapping[str, Any]], cards: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
  """What alerts on each invoice (its id, supplier_id and stated account), and what holds its payment back. Invoices without an
  alert are absent from the result. `cards` are the supplier cards by supplier id: a supplier missing there reads as an empty
  card."""
  changes = [(invoice, classify_payee_change(invoice, cards.get(invoice["supplier_id"], {}))) for invoice in invoices]
  candidates = [(invoice, change) for invoice, change in changes if change["kind"] in ("changed", "new_supplier_account")]
  if not candidates:
    return {}

  new_account_suppliers = list(dict.fromkeys(invoice["supplier_id"] for invoice, change in candidates if change["kind"] == "new_supplier_account"))
  paid = await load_paid_suppliers(session, company_id, new_account_suppliers, {invoice["id"] for invoice in invoices})
  alerting = [
    (invoice, change, alert)
    for invoice, change in candidates
    if (alert := payee_alert_for(change["kind"], invoice["supplier_id"] in paid)) is not None and change["stated_key"]
  ]
  if not alerting:
    return {}

  decisions = await _load_decisions(session, company_id, list(dict.fromkeys(invoice["supplier_id"] for invoice, _, _ in alerting)))
  result: dict[str, dict[str, Any]] = {}
  for invoice, change, alert in alerting:
    decision = decisions.get((invoice["supplier_id"], change["stated_key"]))
    result[invoice["id"]] = {
      "alert": alert,
      "decision": decision,
      "hold": payee_hold_for(alert, decision),
      "stated_key": change["stated_key"],
      "card_key": change["card_key"],
    }
  return result


def hold_for(states: Mapping[str, Mapping[str, Any]], invoice_id: str) -> PayeeHold | None:
  """The invoice's alert as the payment paths need it: the hold, or None when nothing holds the payment back. Shared by the
  payment file and the bank payment preparation so the two channels refuse the same invoices."""
  state = states.get(invoice_id)
  return state["hold"] if state else None


async def read_payee_card(session: AsyncSession, company_id: UUID | str, supplier_id: UUID | str) -> dict[str, Any] | None:
  """The supplier card columns the rules read; None for a supplier the company does not have."""
  row = (await session.execute(_CARD, {"id": str(supplier_id), "c": company_id})).mappings().first()
  return dict(row) if row is not None else None


def _card_of(row: Mapping[str, Any]) -> dict[str, Any]:
  return {column: row[column] for column in _CARD_COLUMNS}


class SupplierPayeeAlertRow(TypedDict):
  """SupplierPayeeChangeDue of src/lib/worklist/types.ts: one row per invoice, the worklist's shape."""

  supplier_invoice_id: str
  supplier_id: str
  supplier_name: str
  supplier_invoice_number: str | None
  arrival_number: int | None
  due_date: str
  alert: PayeeAlert
  decision: PayeeDecision | None
  """None while nobody decided; rejected keeps the payment held."""
  hold: PayeeHold | None
  old_payee: str | None
  """The account the supplier card pays today, as a label; None for an empty card."""
  new_payee: str
  """The account the invoice states, as a label."""


async def list_supplier_payee_alerts(session: AsyncSession, company_id: UUID | str, *, cap: int = 200) -> list[SupplierPayeeAlertRow]:
  """The alerts among the company's unpaid invoices that state an account; at most `cap` invoices are read, earliest due first."""
  result = await session.execute(_UNPAID_WITH_PAYEE, {"c": company_id, "payable": list(PAYABLE_SUPPLIER_INVOICE_STATUSES), "cap": cap})
  rows = list(result.mappings())
  states = await load_payee_holds(session, company_id, rows, {row["supplier_id"]: _card_of(row) for row in rows})
  return [
    {
      "supplier_invoice_id": row["id"],
      "supplier_id": row["supplier_id"],
      "supplier_name": row["supplier_name"] or "",
      "supplier_invoice_number": row["supplier_invoice_number"],
      "arrival_number": row["arrival_number"],
      "due_date": row["due_date"],
      "alert": state["alert"],
      "decision": state["decision"],
      "hold": state["hold"],
      "old_payee": payee_key_label(state["card_key"]) if state["card_key"] else None,
      "new_payee": payee_key_label(state["stated_key"]),
    }
    for row in rows
    if (state := states.get(row["id"])) is not None
  ]


class LastPayeeDecision(TypedDict):
  decision: PayeeDecision
  decided_at: str
  note: str | None


class InvoicePayeeView(TypedDict):
  supplier_invoice_id: str
  supplier_id: str
  supplier_name: str
  kind: PayeeChangeKind
  alert: PayeeAlert | None
  decision: PayeeDecision | None
  hold: PayeeHold | None
  old_payee: str | None
  new_payee: str | None
  new_payee_key: str | None
  """The account the invoice states, as a key; payee_key_giro reads the giro to look up from it."""
  last_decision: LastPayeeDecision | None
  payable: bool
  """Whether a payment could reach the invoice at all (unpaid, not a credit note)."""


async def read_invoice_payee(session: AsyncSession, company_id: UUID | str, supplier_invoice_id: UUID | str) -> InvoicePayeeView | None:
  """Everything the detail page shows about the invoice's stated account. None when the company has no such invoice, which the
  TS answered as SI_NOT_FOUND."""
  invoice = (await session.execute(_ONE_INVOICE, {"id": str(supplier_invoice_id), "c": company_id})).mappings().first()
  if invoice is None:
    return None
  card = _card_of(invoice)
  change = classify_payee_change(invoice, card)
  state = (await load_payee_holds(session, company_id, [invoice], {invoice["supplier_id"]: card})).get(invoice["id"])

  last_decision: LastPayeeDecision | None = None
  if change["stated_key"]:
    params = {"c": company_id, "s": invoice["supplier_id"], "key": change["stated_key"]}
    decided = (await session.execute(_LAST_DECISION, params)).mappings().first()
    if decided is not None:
      last_decision = {"decision": decided["decision"], "decided_at": pg_value(decided["decided_at"]), "note": decided["note"]}

  return {
    "supplier_invoice_id": invoice["id"],
    "supplier_id": invoice["supplier_id"],
    "supplier_name": invoice["supplier_name"] or "",
    "kind": change["kind"],
    "alert": state["alert"] if state else None,
    "decision": state["decision"] if state else None,
    "hold": state["hold"] if state else None,
    "old_payee": payee_key_label(change["card_key"]) if change["card_key"] else None,
    "new_payee": payee_key_label(change["stated_key"]) if change["stated_key"] else None,
    "new_payee_key": change["stated_key"],
    "last_decision": last_decision,
    "payable": not invoice["is_credit_note"] and invoice["remaining_amount"] > 0 and invoice["status"] in PAYABLE_SUPPLIER_INVOICE_STATUSES,
  }


async def decide_supplier_payee(
  ctx: OperationContext,
  supplier_invoice_id: UUID | str,
  decision: PayeeDecision,
  *,
  update_supplier_card: bool | None = None,
  note: str | None = None,
  dry_run: bool = False,
) -> OperationOutcome:
  """Record a person's decision on the account an invoice states. Confirming covers every invoice of the supplier that states the
  same account; unless update_supplier_card is False the card pays it from now on. Rejecting holds every payment of the supplier
  to that account until a person confirms it after all or the card is changed to it. Refused when the invoice states no account
  the company lacks: there is nothing to decide."""
  view = await read_invoice_payee(ctx.session, ctx.company_id, supplier_invoice_id)
  if view is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  if not view["alert"] or not view["new_payee_key"]:
    return OperationOutcome(ok=False, code="SUPPLIER_PAYEE_NOTHING_TO_DECIDE", details={"kind": view["kind"]})
  update_card = decision == "confirmed" and update_supplier_card is not False
  card_columns = card_columns_for_key(view["new_payee_key"]) if update_card else None

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "supplier_invoice_id": view["supplier_invoice_id"],
        "supplier_id": view["supplier_id"],
        "supplier_name": view["supplier_name"],
        "decision": decision,
        "current_supplier_account": view["old_payee"],
        "invoice_account": view["new_payee"],
        "alert": view["alert"],
        "previous_decision": view["decision"],
        "updates_supplier_card": card_columns is not None,
      },
    )

  # The card first: a failed card write leaves nothing decided, so the person retries the whole decision instead of a half of it.
  if card_columns is not None:
    updated = await attempt(
      ctx.session,
      f"UPDATE suppliers SET {', '.join(f'{column} = :{column}' for column in card_columns)} WHERE id = CAST(:supplier AS uuid) AND company_id = :c",
      {**card_columns, "supplier": view["supplier_id"], "c": ctx.company_id},
    )
    if updated.error is not None:
      ctx.log.warning("supplier card update for a payee confirmation failed", supplierId=view["supplier_id"], code=sqlstate(updated.error))
      return OperationOutcome(ok=False, code="SUPPLIER_PAYEE_DECISION_FAILED")

  # A cut inside a surrogate pair drops its half: Postgres stores no lone surrogate.
  kept_note = js_slice(js_trim(note or ""), 500).encode("utf-8", "ignore").decode() or None
  inserted = await attempt(
    ctx.session,
    _INSERT_DECISION,
    {
      "c": ctx.company_id,
      "s": view["supplier_id"],
      "key": view["new_payee_key"],
      "decision": decision,
      "by": ctx.user_id,
      "invoice": view["supplier_invoice_id"],
      "note": kept_note,
      "card_updated": card_columns is not None,
    },
  )
  if inserted.error is not None:
    ctx.log.error("supplier payee decision insert failed", err=db_message(inserted.error))
    return OperationOutcome(ok=False, code="SUPPLIER_PAYEE_DECISION_FAILED")

  return OperationOutcome(
    ok=True,
    data={
      "supplier_invoice_id": view["supplier_invoice_id"],
      "supplier_id": view["supplier_id"],
      "decision": decision,
      "payee": view["new_payee"] or "",
      "supplier_card_updated": card_columns is not None,
    },
  )
