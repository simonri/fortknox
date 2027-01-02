"""The Att göra rows that name what is due (the list reads of src/lib/worklist/categories.ts): overdue invoices, attests, payments,
signatures, the next skattekonto charge. Each answers nothing when it cannot be read (api.agent.worklist.failed_reads), and the count of
each in api.agent.worklist.categories is the count of its list."""

import math
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.worklist.failed_reads import error_reason, log, read_or, read_rows
from api.agent.worklist.overdue_summary import summarize_overdue_invoices
from api.agent.worklist.types import (
  AttestedToPayDue,
  BankSwitchDue,
  DocumentToSignDue,
  ExpensePayoutDue,
  OverdueInvoicesDue,
  PaymentFailedDue,
  PaymentsToSignDue,
  PaymentsVerificationDue,
  SkattekontoPaymentDue,
  SupplierInvoiceAttestDue,
  SupplierPayeeChangeDue,
)
from api.agent.worklist_collections import collection_attention_case_ids
from api.auth.invoicer_role import is_attest_role
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_to_number
from api.companies.entity_type import parse_entity_type
from api.companies.org_number import read_company_org_number
from api.expenses.payout_candidates import group_expense_claims_by_person
from api.invoices.collection_reads import collection_open_invoice_ids
from api.invoices.overdue import OVERDUE_INVOICE_SQL
from api.money import round_ore, to_double
from api.salary.expense_claim_payout_state import list_expense_claims_awaiting_payout
from api.signing.switched_on import signing_switched_on
from api.skatteverket.skattekonto_ocr import SKATTEKONTO_BANKGIRO, resolve_skattekonto_ocr
from api.supplier_invoices.attest_policy import attests_at_any_step, invoice_needs_attest, rule_on_approval
from api.supplier_invoices.attest_policy_read import (
  load_accounting_method,
  load_attest_limits,
  load_attest_policy,
  load_attest_trails,
  load_invoice_projects,
  with_projects,
)
from api.supplier_invoices.attest_queues import load_to_pay_queue
from api.supplier_invoices.lifecycle import ATTESTABLE_SUPPLIER_INVOICE_STATUSES, company_attests_supplier_invoices
from api.transactions.bank_feed_switch_campaign import switch_state_for
from api.transactions.payments.order_failed_payments import list_invoices_after_failed_payment
from api.transactions.payments.order_payment_accounts import read_payment_accounts
from api.transactions.payments.order_pilot import payments_admitted
from api.transactions.payments.order_readiness import payments_readiness
from api.transactions.payments.order_skattekonto_underway import SKATTEKONTO_PAYMENT_COVER_STATUSES, skattekonto_payments_covering
from api.transactions.payments.order_unsigned_payments import read_unsigned_payments
from api.transactions.payments.order_verification_record import read_verification_record
from api.transactions.payments.order_verification_state import RENEWAL_DUE_STATES, derive_verification_state
from api.transactions.payments.payee_alerts import list_supplier_payee_alerts

type Row = dict[str, Any]

# How many invoices awaiting attest one person's rows are read from, oldest due date first.
_ATTEST_DUE_SCAN_CAP: Final = 200

# How many of one person's pending signer rows a list reads; nobody has more open at once.
_DOCUMENTS_TO_SIGN_SCAN_CAP: Final = 100

PAYMENTS_VERIFICATION_ACTIVITY_DAYS: Final = 60
"""How far back a bank payment or a payment file shows that a company pays its suppliers here."""


def _uuid(value: UUID | str) -> UUID:
  return value if isinstance(value, UUID) else UUID(value)


# Overdue invoices ---------------------------------------------------------------------------------------------------------------------


async def list_collections_view_invoice_ids(session: AsyncSession, company_id: UUID | str) -> set[str]:
  """listCollectionsViewInvoiceIds: the invoices the "Hos inkasso" view lists, an open case past delivery or a case a person must look at.
  They have their own status chip and Att göra rows, so the overdue group leaves them out. A failed read is logged and leaves nothing out:
  an overdue invoice is shown twice rather than hidden."""
  ids: set[str] = set()
  try:
    async with session.begin_nested():
      ids |= {str(row["invoice_id"]) for row in await collection_open_invoice_ids(session, _uuid(company_id)) if row["in_collection"]}
  except Exception as error:
    log.warn("worklist overdue_invoice: open collection cases unavailable", {"companyId": str(company_id), **error_reason(error)})
  try:
    async with session.begin_nested():
      ids |= {str(row["invoice_id"]) for row in await collection_attention_case_ids(session, company_id)}
  except Exception as error:
    log.warn("worklist overdue_invoice: collection attention unavailable", {"companyId": str(company_id), **error_reason(error)})
  return ids


async def list_overdue_invoice_rows(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> list[Row]:
  """listOverdueInvoiceRows: the overdue customer invoices, oldest due date first, as the Förfallna view lists them: past due with an open
  remainder whatever the stored status, without the "Hos inkasso" view's. Raises on a failed invoice read; the callers soft-fail."""
  rows = await read_rows(
    session,
    f"""SELECT id, invoice_number, customer_id, status, due_date, total, total_sek, remaining_amount, currency FROM invoices
         WHERE company_id = CAST(:c AS uuid) AND {OVERDUE_INVOICE_SQL} ORDER BY due_date, id""",
    c=str(company_id),
    today=today or today_iso_stockholm(),
  )
  held = await list_collections_view_invoice_ids(session, company_id)
  return [row for row in rows if row["id"] not in held]


async def get_overdue_invoices_due(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> OverdueInvoicesDue | None:
  """getOverdueInvoicesDue: OverdueInvoicesDue {count, remaining_sek, unconverted_count, oldest_due_date, oldest_days_overdue}, the overdue
  customer invoices as one Att göra item; None when none is overdue."""
  day = today or today_iso_stockholm()

  async def read() -> OverdueInvoicesDue | None:
    return summarize_overdue_invoices(await list_overdue_invoice_rows(session, company_id, day), day)

  return await read_or(session, "overdue_invoice", company_id, None, read)


# Supplier invoices --------------------------------------------------------------------------------------------------------------------


async def list_supplier_invoice_attests_due(session: AsyncSession, company_id: UUID | str, user_id: UUID | str) -> list[SupplierInvoiceAttestDue]:
  """listSupplierInvoiceAttestsDue: SupplierInvoiceAttestDue, one per supplier invoice waiting for this user's attest under the company's
  attest policy, soonest due first. Empty when the policy is off, the company keeps kontantmetoden or the user is no attester.

  An invoice waits for the user when it is not attested, the policy requires attest and the user's approval would count now
  (rule_on_approval records it): an invoice above the controller's limit is the CEO's row, with ordered steps a row is the
  förattestant's until the förattest is given, and a substitute gets the rows of the attester they stand in for."""
  user = str(user_id)

  async def read() -> list[SupplierInvoiceAttestDue]:
    policy = await load_attest_policy(session, company_id)
    if not policy["enabled"] or not attests_at_any_step(policy, user):
      return []
    method = await load_accounting_method(session, company_id)
    limits = await load_attest_limits(session, company_id)
    members = await read_rows(session, "SELECT user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid)", c=str(company_id))
    # The members whose attest can count, a viewer the policy names among them.
    attesters = {member["user_id"] for member in members if is_attest_role(member["role"])}
    if user not in attesters or not company_attests_supplier_invoices(method, policy["enabled"]):
      return []
    invoices = await read_rows(
      session,
      """SELECT si.id, si.user_id, si.supplier_invoice_number, si.arrival_number, si.total, si.total_sek, si.exchange_rate, si.currency,
                si.due_date, si.is_credit_note, s.name AS supplier_name
           FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
          WHERE si.company_id = CAST(:c AS uuid) AND si.status = ANY(:statuses) AND si.approved_at IS NULL AND NOT si.is_credit_note
          ORDER BY si.due_date LIMIT :cap""",
      c=str(company_id),
      statuses=list(ATTESTABLE_SUPPLIER_INVOICE_STATUSES),
      cap=_ATTEST_DUE_SCAN_CAP,
    )
    governed = [
      invoice for invoice in invoices if invoice_needs_attest(policy, method, invoice) and (policy["preparer_may_attest"] or invoice["user_id"] != user)
    ]
    ids = [invoice["id"] for invoice in governed]
    projects = await load_invoice_projects(session, company_id, policy, ids)
    trails = await load_attest_trails(session, company_id, ids)
    return [
      {
        "supplier_invoice_id": invoice["id"],
        "supplier_name": invoice["supplier_name"],
        "supplier_invoice_number": invoice["supplier_invoice_number"],
        "arrival_number": invoice["arrival_number"],
        "total": invoice["total"],
        "currency": invoice["currency"],
        "due_date": invoice["due_date"],
      }
      for invoice in governed
      if rule_on_approval(policy, method, with_projects(invoice, projects), trails.get(invoice["id"], []), user, attesters, limits=limits)["kind"] == "record"
    ]

  return await read_or(session, "supplier_invoice_attest_due", company_id, [], read)


async def list_attested_to_pay_due(
  session: AsyncSession, company_id: UUID | str, *, today: str | None = None, payments_failed: Sequence[Mapping[str, Any]] | None = None
) -> AttestedToPayDue | None:
  """listAttestedToPayDue: AttestedToPayDue {count, next_due, overdue}, the supplier invoices still to pay ("Betala N leverantörsfakturor"),
  the ones the Att betala tab lists. Less the invoices the payment_failed rows show, so one payment is one row: `payments_failed` when the
  caller already has that list, else read only once an invoice could be ready. None when there is nothing to pay."""

  async def leave_out() -> Collection[str]:
    shown = await list_payments_failed_due(session, company_id) if payments_failed is None else payments_failed
    return {row["supplier_invoice_id"] for row in shown}

  async def read() -> AttestedToPayDue | None:
    queue = (await load_to_pay_queue(session, company_id, today or today_iso_stockholm(), leave_out=leave_out))["queue"]
    if queue["count"] == 0 or not queue["next_due"]:
      return None
    return {"count": queue["count"], "next_due": queue["next_due"], "overdue": queue["overdue"]}

  return await read_or(session, "attested_to_pay", company_id, None, read)


async def list_supplier_payee_changes_due(session: AsyncSession, company_id: UUID | str) -> list[SupplierPayeeChangeDue]:
  """listSupplierPayeeChangesDue: SupplierPayeeChangeDue, one per supplier invoice whose stated bank details nobody decided on, oldest due
  date first. A rejected account leaves the list (the invoice says so); a confirmed one never alerts."""

  async def read() -> list[SupplierPayeeChangeDue]:
    return [row for row in await list_supplier_payee_alerts(session, company_id) if row["decision"] is None]

  return await read_or(session, "supplier_payee_change", company_id, [], read)


async def list_payments_failed_due(session: AsyncSession, company_id: UUID | str) -> list[PaymentFailedDue]:
  """listPaymentsFailedDue: PaymentFailedDue, one per supplier invoice still to pay whose newest bank payment the bank rejected or that
  failed, most pressing due date first."""
  return await read_or(session, "payment_failed", company_id, [], lambda: list_invoices_after_failed_payment(session, company_id))


# Bank payments and connections --------------------------------------------------------------------------------------------------------


async def list_payments_to_sign_due(session: AsyncSession, company_id: UUID | str) -> PaymentsToSignDue | None:
  """listPaymentsToSignDue: PaymentsToSignDue, the bank payments waiting for a person's approval or BankID signature as one grouped row;
  None when there are none."""
  return await read_or(session, "payments_to_sign", company_id, None, lambda: read_unsigned_payments(session, company_id))


async def _paid_suppliers_since(session: AsyncSession, company_id: UUID | str, since: datetime) -> bool:
  """Whether the company made a bank payment or a payment file since then (cancelled ones too: the intent counts)."""
  [row] = await read_rows(
    session,
    """SELECT EXISTS (SELECT 1 FROM payment_orders WHERE company_id = CAST(:c AS uuid) AND created_at >= :since)
           OR EXISTS (SELECT 1 FROM supplier_payment_batches WHERE company_id = CAST(:c AS uuid) AND created_at >= :since) AS paid""",
    c=str(company_id),
    since=since,
  )
  return row["paid"]


async def list_payments_verification_due(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> PaymentsVerificationDue | None:
  """listPaymentsVerificationDue: PaymentsVerificationDue {state, valid_until, days_left}, the payments verification to start or renew. Read
  off the stored record alone, never the provider. None for a company outside the pilot or the paid plan, with nothing on file, or, for the
  first time, without a bank payment or payment file in the last 60 days or an account that needs the verification."""
  at = now or datetime.now(UTC)

  async def read() -> PaymentsVerificationDue | None:
    if not (await payments_admitted(session, _uuid(company_id)))["ok"]:
      return None
    record = await read_verification_record(session, company_id)
    if record is None:
      return None
    derived = derive_verification_state(record, at)
    if derived["state"] in RENEWAL_DUE_STATES:
      return {"state": derived["state"], "valid_until": derived["valid_until"], "days_left": derived["days_left"]}
    # The first time: the provider said not verified and nobody made a form.
    if derived["state"] != "not_started" or not record["checked_at"]:
      return None
    if not await _paid_suppliers_since(session, company_id, at - timedelta(days=PAYMENTS_VERIFICATION_ACTIVITY_DAYS)):
      return None
    accounts = await read_payment_accounts(session, company_id)
    if payments_readiness(available=True, accounts=accounts, verification=derived) != "verification_needed":
      return None
    return {"state": "not_started", "valid_until": None, "days_left": None}

  return await read_or(session, "payments_verification_renewal", company_id, None, read)


async def list_bank_switch_due(session: AsyncSession, company_id: UUID | str, now: datetime | None = None) -> list[BankSwitchDue]:
  """listBankSwitchDue: BankSwitchDue, one per Enable Banking connection the switch campaign still waits for. Empty while the campaign is off
  or does not apply to the company."""

  async def read() -> list[BankSwitchDue]:
    state = await switch_state_for(session, _uuid(company_id), now=now or datetime.now(UTC))
    if state is None:
      return []
    deadline = {key: state[key] for key in ("deadline", "days_left", "passed", "urgent")}
    return [{"connection_id": pending["connection_id"], "bank_name": pending["bank_name"], **deadline} for pending in state["pending"]]

  return await read_or(session, "bank_switch", company_id, [], read)


# People -------------------------------------------------------------------------------------------------------------------------------


async def list_expense_payouts_due(session: AsyncSession, company_id: UUID | str) -> list[ExpensePayoutDue]:
  """listExpensePayoutsDue: ExpensePayoutDue, one per person owed for utlägg, oldest debt first. A claim on a salary run is repaid with that
  salary and is no payout to make."""

  async def read() -> list[ExpensePayoutDue]:
    return group_expense_claims_by_person(await list_expense_claims_awaiting_payout(session, company_id))

  return await read_or(session, "expense_payout", company_id, [], read)


async def list_documents_to_sign(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, now: datetime | None = None) -> list[DocumentToSignDue]:
  """listDocumentsToSign: DocumentToSignDue, one per document waiting for this user's BankID signature in the company, soonest expiry first.
  Empty while signing is switched off (nobody could sign them). Never reads the signer's token or BankID session."""
  if not signing_switched_on(str(company_id)):
    return []

  async def read() -> list[DocumentToSignDue]:
    rows = await read_rows(
      session,
      """SELECT s.id AS signer_id, s.signing_request_id, r.title, s.role_label, r.expires_at
           FROM signing_request_signers s JOIN signing_requests r ON r.id = s.signing_request_id AND r.company_id = s.company_id
          WHERE s.company_id = CAST(:c AS uuid) AND s.user_id = CAST(:u AS uuid) AND s.status = 'pending'
            AND r.status = 'open' AND r.expires_at > :now
          ORDER BY r.expires_at LIMIT :cap""",
      c=str(company_id),
      u=str(user_id),
      now=now or datetime.now(UTC),
      cap=_DOCUMENTS_TO_SIGN_SCAN_CAP,
    )
    return cast(list[DocumentToSignDue], rows)

  return await read_or(session, "documents_to_sign", company_id, [], read)


# The skattekonto ----------------------------------------------------------------------------------------------------------------------


async def _read_balance_snapshot(session: AsyncSession, company_id: UUID | str) -> Mapping[str, Any]:
  """The saldo response the Skatteverket sync last stored. Empty without one or when it cannot be read: "balance unknown", never "balance
  zero", so the full charge is then the honest amount to show."""
  try:
    async with session.begin_nested():
      rows = await read_rows(
        session,
        """SELECT value FROM extension_data
            WHERE company_id = CAST(:c AS uuid) AND extension_id = 'skatteverket' AND key = 'skattekonto_balance_snapshot'""",
        c=str(company_id),
      )
  except Exception:
    return {}
  value = rows[0]["value"] if rows else None
  return value if isinstance(value, Mapping) else {}


def _balance_of(snapshot: Mapping[str, Any]) -> Decimal | None:
  """`Number(snapshot.saldo.saldoSkatteverket)` to the öre, None when there is no such number."""
  saldo = snapshot.get("saldo")
  if not isinstance(saldo, Mapping) or "saldoSkatteverket" not in saldo:
    return None
  raw = saldo["saldoSkatteverket"]
  if raw is not None and not isinstance(raw, int | float | str):
    return None
  number = js_to_number(raw) if isinstance(raw, str) else to_double(raw or 0)
  return round_ore(number) if math.isfinite(number) else None


async def _skattekonto_payments_underway(session: AsyncSession, company_id: UUID | str, fetched_at: datetime | None) -> Decimal:
  """What the company's bank payments to the skattekonto already cover and the synced saldo cannot show yet. A failed read covers nothing,
  so the row keeps showing the shortfall."""

  async def read() -> Decimal:
    orders = await read_rows(
      session,
      """SELECT o.amount, o.status, o.executed_at, b.id AS batch_id, b.status AS batch_status, b.signing_started_at
           FROM payment_orders o LEFT JOIN payment_order_batches b ON b.id = o.batch_id AND b.company_id = o.company_id
          WHERE o.company_id = CAST(:c AS uuid) AND o.purpose = 'skattekonto' AND o.status = ANY(:statuses)""",
      c=str(company_id),
      statuses=list(SKATTEKONTO_PAYMENT_COVER_STATUSES),
    )
    return skattekonto_payments_covering([_cover(order) for order in orders], fetched_at, datetime.now(UTC))

  return await read_or(session, "skattekonto_payment_due", company_id, Decimal(0), read)


def _instant(value: str | None) -> datetime | None:
  return datetime.fromisoformat(value) if value else None


def _cover(order: Mapping[str, Any]) -> Row:
  signing = {"status": order["batch_status"], "signing_started_at": _instant(order["signing_started_at"])} if order["batch_id"] else None
  return {"amount": order["amount"], "status": order["status"], "executed_at": _instant(order["executed_at"]), "signing": signing}


async def _skattekonto_ocr(session: AsyncSession, company_id: UUID | str) -> str | None:
  """The reference to pay with. None without an org number to derive it from: the row still shows, and the user reads the OCR off
  Skatteverket instead."""

  async def legal_form() -> Any:
    rows = await read_rows(session, "SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)", c=str(company_id))
    return rows[0]["entity_type"] if rows else None

  entity_type = await read_or(session, "skattekonto_payment_due", company_id, None, legal_form)
  try:
    async with session.begin_nested():
      org_number = await read_company_org_number(session, company_id)
      return await resolve_skattekonto_ocr(session, company_id, org_number, parse_entity_type(entity_type)) if org_number else None
  except Exception as error:
    log.warn("worklist skattekonto_payment_due: OCR could not be derived", {"companyId": str(company_id), **error_reason(error)})
    return None


async def list_skattekonto_payment_due(session: AsyncSession, company_id: UUID | str, today: str | None = None) -> SkattekontoPaymentDue | None:
  """listSkattekontoPaymentDue: SkattekontoPaymentDue {due, charge, balance, amount, count, ocr, bankgiro}, the next skattekonto charge the
  balance does not cover: the earliest due date on or after today among Skatteverket's upcoming rows (ignored rows included, Skatteverket
  draws them regardless of our flag), the sum drawn that day, and the shortfall against the last synced saldo, less what the company's bank
  payments already cover. None when no money has to move."""
  day = today or today_iso_stockholm()

  async def read_upcoming() -> list[Row]:
    return await read_rows(
      session,
      """SELECT COALESCE(forfallodatum, transaktionsdatum) AS due, belopp_skatteverket FROM skattekonto_transactions
          WHERE company_id = CAST(:c AS uuid) AND status = 'upcoming'""",
      c=str(company_id),
    )

  upcoming = [row for row in await read_or(session, "skattekonto_payment_due", company_id, [], read_upcoming) if row["due"] >= day]
  if not upcoming:
    return None
  due = min(row["due"] for row in upcoming)
  drawn = [row["belopp_skatteverket"] for row in upcoming if row["due"] == due]
  charge = round_ore(abs(sum(drawn, Decimal(0))))
  if charge <= 0:
    return None

  snapshot = await _read_balance_snapshot(session, company_id)
  balance = _balance_of(snapshot)
  if balance is not None and balance >= charge:
    return None
  shortfall = charge if balance is None else round_ore(charge - balance)
  # A payment made through the bank is not in the saldo yet: Hem and the payment dialog must never ask for it again.
  fetched = snapshot.get("fetchedAt")
  fetched_at = datetime.fromtimestamp(fetched / 1000, UTC) if isinstance(fetched, int | float) and not isinstance(fetched, bool) else None
  amount = round_ore(shortfall - await _skattekonto_payments_underway(session, company_id, fetched_at))
  if amount <= 0:
    return None
  return {
    "due": due,
    "charge": charge,
    "balance": balance,
    "amount": amount,
    "count": len(drawn),
    "ocr": await _skattekonto_ocr(session, company_id),
    "bankgiro": SKATTEKONTO_BANKGIRO,
  }
