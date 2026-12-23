"""Changed supplier bank details, from the invoice's arrival to its payment (src/lib/payments/payee-alerts.ts).

The rules are pure (payee_change); this module reads what they need. Only what holds a payment back is ported
(loadPaidSuppliers, loadPayeeHolds, holdFor), early by banking.delta.10 for the payment file; banking.api.17 ports the lists, the
invoice's view and the decision.

load_payee_holds is derived every time from the invoice, the card and the decisions, never stored, so an edited card, a later
invoice and every create path agree. Nothing here pays or blocks by itself: batch_eligibility turns a hold into the exclusion
reasons payee_unconfirmed and payee_rejected.

A PayeeAlertState is `{"alert", "decision", "hold", "stated_key", "card_key"}`.
"""

from collections.abc import Collection, Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.transactions.payments.payee_change import PayeeDecision, PayeeHold, classify_payee_change, payee_alert_for, payee_hold_for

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
