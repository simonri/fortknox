"""The RPCs that write a draft bank payment order: create_payment_orders (called by order_prepare) and
create_skattekonto_payment_order (called by order_prepare_skattekonto). Both decide the payee themselves: a caller never says that an
account is known, and never names the skattekonto's bankgiro.
"""

import json
import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_row
from api.cash_accounts.ledger_slots import normalize_iban
from api.supplier_invoices.rpc_common import RpcRaise
from api.transactions.payments.batch_eligibility import PAYABLE_SUPPLIER_INVOICE_STATUSES
from api.transactions.payments.order_skattekonto_day import OPEN_SKATTEKONTO_ORDER_STATUSES
from api.transactions.payments.order_status import is_open_payment_order

_TOLERANCE = Decimal("0.005")
_FREE_TEXT_ACCOUNT = re.compile(r"(\d{4}|8\d{4})[-\s]+([\d\s-]{5,15})", re.ASCII)
_OCR = re.compile(r"[0-9]{2,25}")


def _refused(code: str, details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, "details": details}


def _round(amount: Decimal) -> Decimal:
  """SQL round(amount, 2)."""
  return amount.quantize(Decimal("0.01"), ROUND_HALF_UP)


def _constraint(error: DBAPIError) -> str | None:
  return next((name for e in (error.orig, getattr(error.orig, "__cause__", None)) if (name := getattr(e, "constraint_name", None))), None)


async def _check_actor(session: AsyncSession, company_id: UUID, user_id: UUID) -> dict[str, Any] | None:
  """The actor holds a write role (42501 otherwise); the refusal of a sandbox company, whose teardown refuses on purpose to unwind a
  payment order."""
  row = (
    await session.execute(
      text("""
        SELECT (SELECT role FROM company_members WHERE company_id = :c AND user_id = :u) AS role,
               EXISTS (SELECT 1 FROM company_settings WHERE company_id = :c AND is_sandbox) AS sandbox
      """),
      {"c": company_id, "u": user_id},
    )
  ).one()
  if row.role not in ("owner", "admin", "member"):
    raise RpcRaise(f"unauthorized: caller has no write role in company {company_id}", "42501")
  return _refused("sandbox", "bank payments are not available in a sandbox company") if row.sandbox else None


# ── the payee check (payment_order_payee_key, payment_order_payee_check) ─────────────────────────────────────────


def _digits(value: str | None) -> str | None:
  return re.sub(r"[^0-9]", "", value or "") or None


def _payee_key(type_: str | None, source: Mapping[str, Any], prefix: str = "payee_") -> str | None:
  """payment_order_payee_key over the `<prefix>bankgiro/plusgiro/clearing/account/iban` columns of `source`: one account as one
  comparable text, None when the type's columns name none."""
  if type_ in ("bankgiro", "plusgiro"):
    number = _digits(source.get(f"{prefix}{type_}"))
    return f"{type_}:{number}" if number else None
  if type_ == "bank_account":
    clearing, account = _digits(source.get(f"{prefix}clearing")), _digits(source.get(f"{prefix}account"))
    return f"bank_account:{clearing}:{account}" if clearing and account else None
  if type_ == "iban":
    iban = normalize_iban(source.get(f"{prefix}iban"))
    return f"iban:{iban}" if iban else None
  return None


def _first_key(source: Mapping[str, Any], types: Sequence[str]) -> str | None:
  return next((key for type_ in types if (key := _payee_key(type_, source))), None)


async def _confirmed_payees(session: AsyncSession, company_id: UUID, supplier_id: UUID) -> set[str | None]:
  """The accounts a person approved an order to for this supplier, once the bank held its payment. approved_by is set only by a
  person's approval: an agent may prepare an order, never approve it."""
  rows = await session.execute(
    text("""
      SELECT po.payee_type, po.payee_bankgiro, po.payee_plusgiro, po.payee_clearing, po.payee_account, po.payee_iban
        FROM payment_orders po JOIN supplier_invoices si ON si.id = po.supplier_invoice_id AND si.company_id = po.company_id
       WHERE po.company_id = :c AND si.supplier_id = :s AND po.approved_by IS NOT NULL
         AND (po.provider_payment_id IS NOT NULL
              OR EXISTS (SELECT 1 FROM payment_order_events e
                          WHERE e.payment_order_id = po.id AND e.company_id = po.company_id AND e.event_type = 'provider_cancelled'))
    """),
    {"c": company_id, "s": supplier_id},
  )
  return {_payee_key(row["payee_type"], row) for row in rows.mappings()}


async def _payee_check(session: AsyncSession, company_id: UUID, order: Mapping[str, Any], invoice: Mapping[str, Any]) -> str:
  """payment_order_payee_check: 'mismatch' when the payee is not the account its source names, 'changed' when the invoice states
  another account than the supplier card (whichever is paid), 'known' when a person approved a payment to it before, else 'new'."""
  type_ = order.get("payee_type")
  chosen = _payee_key(type_, order)
  if chosen is None:
    return "mismatch"
  card = {
    "payee_bankgiro": invoice["card_bankgiro"],
    "payee_plusgiro": invoice["card_plusgiro"],
    "payee_clearing": invoice["card_clearing"],
    "payee_account": invoice["card_account"],
    "payee_iban": invoice["card_iban"],
  }
  free = _FREE_TEXT_ACCOUNT.fullmatch((invoice["card_free_text"] or "").strip(" "))
  card_free = f"bank_account:{free[1]}:{_digits(free[2]) or ''}" if free else None
  card_same = _payee_key(type_, card) or (card_free if type_ == "bank_account" else None)
  source = order.get("payee_source")
  if not ((source == "invoice" and chosen == _payee_key(type_, invoice)) or (source == "supplier" and chosen == card_same)):
    return "mismatch"
  stated = _first_key(invoice, ("bankgiro", "plusgiro", "bank_account", "iban"))
  on_card = _first_key(card, ("bankgiro", "plusgiro", "bank_account")) or card_free
  if stated and on_card and stated != on_card:
    return "changed"
  return "known" if chosen in await _confirmed_payees(session, company_id, invoice["supplier_id"]) else "new"


# ── create_payment_orders ───────────────────────────────────────────────────────────────────────────────────────

_LOCK_INVOICES = text("""
  SELECT id FROM supplier_invoices WHERE company_id = :c AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[])) ORDER BY id FOR UPDATE
""")

_INVOICES = text("""
  SELECT si.id, si.supplier_id, si.status, si.is_credit_note, si.currency, si.remaining_amount, si.payee_bankgiro, si.payee_plusgiro,
         si.payee_clearing, si.payee_account, si.payee_iban, s.bankgiro AS card_bankgiro, s.plusgiro AS card_plusgiro,
         s.clearing_number AS card_clearing, s.account_number AS card_account, s.iban AS card_iban, s.bank_account AS card_free_text
    FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = si.company_id
   WHERE si.company_id = :c AND si.id = ANY(CAST(:ids AS uuid[])) ORDER BY si.id
""")

# An open file batch: still 'created' with the invoice not paid (a batch never closes by itself; payment is what settles it).
_IN_PAYMENT_FILE = text("""
  SELECT i.supplier_invoice_id, b.id AS batch_id
    FROM supplier_payment_batch_items i
    JOIN supplier_payment_batches b ON b.id = i.batch_id AND b.company_id = i.company_id
    JOIN supplier_invoices si ON si.id = i.supplier_invoice_id AND si.company_id = i.company_id
   WHERE i.company_id = :c AND i.supplier_invoice_id = ANY(CAST(:ids AS uuid[])) AND b.status = 'created' AND si.status <> 'paid'
""")

_INSERT = text("""
  WITH inserted AS (
    INSERT INTO payment_orders (
      company_id, user_id, purpose, supplier_invoice_id, status, amount, currency, requested_execution_date, cash_account_id, debtor_snapshot,
      payee_type, payee_bankgiro, payee_plusgiro, payee_clearing, payee_account, payee_iban, payee_bic, payee_name, payee_source, payee_check,
      reference_type, reference, idempotency_key)
    VALUES (:c, :u, 'supplier_invoice', CAST(CAST(:supplier_invoice_id AS text) AS uuid), 'draft', round(CAST(CAST(:amount AS text) AS numeric), 2),
            :currency, CAST(CAST(:requested_execution_date AS text) AS date), CAST(CAST(:cash_account_id AS text) AS uuid), CAST(:debtor AS jsonb),
            :payee_type, :payee_bankgiro, :payee_plusgiro, :payee_clearing, :payee_account, :payee_iban, :payee_bic, :payee_name, :payee_source,
            :payee_check, :reference_type, :reference, :idempotency_key)
    RETURNING id)
  INSERT INTO payment_order_events (company_id, payment_order_id, event_type, to_status, actor_user_id)
  SELECT :c, inserted.id, 'created', 'draft', :u FROM inserted
""")
_INSERT_TEXTS = (
  *("payee_type", "payee_bankgiro", "payee_plusgiro", "payee_clearing", "payee_account", "payee_iban", "payee_bic", "payee_name", "payee_source"),
  *("reference_type", "reference", "idempotency_key"),
)
_INSERT_CASTS = ("supplier_invoice_id", "amount", "requested_execution_date", "cash_account_id")


def _text_or_none(value: Any) -> str | None:
  return None if value is None else str(value)


async def create_payment_orders(session: AsyncSession, company_id: UUID, orders: Sequence[Mapping[str, Any]], user_id: UUID) -> dict[str, Any]:
  """The `create_payment_orders(p_company_id, p_orders, p_user_id)` RPC: `{ok, orders}` with the draft orders and their 'created' events
  (an idempotency_key seen before answers its order), or `{ok: False, code, details}`: sandbox, invalid_payload, idempotency_mismatch,
  ineligible, currency_mismatch, amount_exceeds_remaining, in_payment_file, already_in_payment (an order is open on the invoice, or its
  bank money left unmatched) or payee_mismatch. All or nothing. Raises 42501 for a caller without a write role."""
  async with session.begin_nested():
    return await _create(session, company_id, orders, user_id)


async def _create(session: AsyncSession, company_id: UUID, orders: Sequence[Mapping[str, Any]], user_id: UUID) -> dict[str, Any]:
  if refusal := await _check_actor(session, company_id, user_id):
    return refusal
  if not orders:
    return _refused("invalid_payload", "no orders")
  if any(o.get("supplier_invoice_id") is None or o.get("idempotency_key") is None for o in orders):
    return _refused("invalid_payload", "supplier_invoice_id and idempotency_key are required")
  keys = [str(o["idempotency_key"]) for o in orders]
  if len(set(keys)) != len(keys):
    return _refused("invalid_payload", "each order needs its own idempotency_key")

  # The invoices are locked in id order before anything another writer could change is read: concurrent creators (orders or file batches),
  # a claim and an undone match all take these rows first, so they queue on the first shared row.
  await session.execute(_LOCK_INVOICES, {"c": company_id, "ids": [str(o["supplier_invoice_id"]) for o in orders]})

  replays = {
    row.idempotency_key: row
    for row in await session.execute(
      text("SELECT id, idempotency_key, supplier_invoice_id FROM payment_orders WHERE company_id = :c AND idempotency_key = ANY(CAST(:keys AS text[]))"),
      {"c": company_id, "keys": keys},
    )
  }
  reused = [
    {"idempotency_key": key, "payment_order_id": str(replays[key].id)}
    for key, order in zip(keys, orders, strict=True)
    if key in replays and replays[key].supplier_invoice_id != UUID(str(order["supplier_invoice_id"]))
  ]
  if reused:
    return _refused("idempotency_mismatch", reused)

  new = [(UUID(str(order["supplier_invoice_id"])), order) for key, order in zip(keys, orders, strict=True) if key not in replays]
  if new and (refusal := await _insert(session, company_id, new, user_id)):
    return refusal
  created = await session.execute(
    text("SELECT * FROM payment_orders WHERE company_id = :c AND idempotency_key = ANY(CAST(:keys AS text[])) ORDER BY created_at, id"),
    {"c": company_id, "keys": keys},
  )
  return {"ok": True, "orders": [pg_row(row) for row in created.mappings()]}


async def _insert(session: AsyncSession, company_id: UUID, new: Sequence[tuple[UUID, Mapping[str, Any]]], user_id: UUID) -> dict[str, Any] | None:
  """The rechecks under the lock and the writes; the refusal, or None once the orders are written."""
  ids = sorted({invoice_id for invoice_id, _ in new})
  if len(ids) != len(new):
    return _refused("invalid_payload", "one order per supplier invoice")
  scope = {"c": company_id, "ids": ids}
  invoices = {row["id"]: row for row in (await session.execute(_INVOICES, scope)).mappings()}
  if missing := [id_ for id_ in ids if id_ not in invoices]:
    return _refused("ineligible", [{"id": str(id_), "reason": "not_found"} for id_ in missing])
  if unpayable := [i for i in invoices.values() if i["status"] not in PAYABLE_SUPPLIER_INVOICE_STATUSES or i["is_credit_note"]]:
    return _refused("ineligible", [{"id": str(i["id"]), "reason": "credit_note" if i["is_credit_note"] else "not_payable"} for i in unpayable])

  def currency(value: str | None) -> str:
    return ("SEK" if value is None else value).upper()

  if other := [i for id_, order in new if currency(order.get("currency")) != currency((i := invoices[id_])["currency"])]:
    return _refused("currency_mismatch", [{"id": str(i["id"]), "invoice_currency": i["currency"]} for i in other])
  too_much = [
    id_
    for id_, order in new
    if order.get("amount") is not None
    and (remaining := invoices[id_]["remaining_amount"]) is not None
    and Decimal(str(order["amount"])) > remaining + _TOLERANCE
  ]
  if too_much:
    return _refused("amount_exceeds_remaining", [{"id": str(id_)} for id_ in too_much])

  if in_file := (await session.execute(_IN_PAYMENT_FILE, scope)).all():
    return _refused("in_payment_file", [{"id": str(row.supplier_invoice_id), "batch_id": str(row.batch_id)} for row in in_file])
  existing = await session.execute(
    text("""
      SELECT id, supplier_invoice_id, status, supplier_invoice_payment_id FROM payment_orders
       WHERE company_id = :c AND supplier_invoice_id = ANY(CAST(:ids AS uuid[]))
    """),
    scope,
  )
  if covering := [row for row in existing.mappings() if is_open_payment_order(row)]:
    return _refused("already_in_payment", [{"id": str(row["supplier_invoice_id"]), "payment_order_id": str(row["id"])} for row in covering])

  checks = {id_: await _payee_check(session, company_id, order, invoices[id_]) for id_, order in new}
  if mismatched := [id_ for id_ in ids if checks[id_] == "mismatch"]:
    return _refused("payee_mismatch", [{"id": str(id_)} for id_ in mismatched])

  # The table's CHECKs and composite FKs still fire and abort the whole call. The one-open-order index is the last word on a race the
  # locks above did not see: a clean refusal, not an error.
  try:
    async with session.begin_nested():
      for id_, order in new:
        await session.execute(
          _INSERT,
          {
            **{column: _text_or_none(order.get(column)) for column in (*_INSERT_CASTS, *_INSERT_TEXTS)},
            "c": company_id,
            "u": user_id,
            "currency": currency(order.get("currency")),
            "debtor": json.dumps(order.get("debtor_snapshot"), default=str),
            "payee_check": checks[id_],
          },
        )
  except DBAPIError as e:
    if pg_error_code(e) == "23505" and _constraint(e) == "uq_payment_orders_open_per_supplier_invoice":
      return _refused("already_in_payment", [{"id": str(id_)} for id_ in ids])
    raise
  return None


# ── create_skattekonto_payment_order ────────────────────────────────────────────────────────────────────────────


async def create_skattekonto_payment_order(
  session: AsyncSession,
  company_id: UUID,
  cash_account_id: UUID | str | None,
  debtor_snapshot: Mapping[str, Any] | None,
  amount: Decimal | None,
  requested_execution_date: str | None,
  reference: str | None,
  idempotency_key: str | None,
  user_id: UUID,
) -> dict[str, Any]:
  """The `create_skattekonto_payment_order(p_company_id, p_cash_account_id, p_debtor_snapshot, p_amount, p_requested_execution_date,
  p_reference, p_idempotency_key, p_user_id)` RPC: `{ok, order}` with the day's draft, with `merged: {previous_amount, added_amount}`
  when the amount was added to the day's open order (crm#1485), or `{ok: False, code, details}`: sandbox, invalid_payload,
  idempotency_mismatch or already_in_payment. Raises 42501 for a caller without a write role."""
  async with session.begin_nested():
    if refusal := await _check_actor(session, company_id, user_id):
      return refusal
    if (
      not idempotency_key
      or len(idempotency_key) > 200
      or cash_account_id is None
      or requested_execution_date is None
      or not isinstance(debtor_snapshot, Mapping)
    ):
      return _refused("invalid_payload", "cash account, debtor, execution date and idempotency_key are required")
    if amount is None or _round(amount) <= 0:
      return _refused("invalid_payload", "the amount must be above zero")
    if reference is None or not _OCR.fullmatch(reference):
      return _refused("invalid_payload", "the reference is the OCR number, digits only")
    params = {
      "c": company_id,
      "u": user_id,
      "cash": str(cash_account_id),
      "debtor": json.dumps(dict(debtor_snapshot), default=str),
      "amount": _round(amount),
      "day": requested_execution_date,
      "reference": reference,
      "key": idempotency_key,
    }
    return await _create_skattekonto(session, params)


async def _one(session: AsyncSession, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), dict(params))).mappings().one_or_none()
  return dict(row) if row else None


async def _create_skattekonto(session: AsyncSession, params: dict[str, Any]) -> dict[str, Any]:
  scope = {"c": params["c"]}
  # There is no invoice row to lock, so concurrent creates of a company queue on its key instead of racing past the checks below.
  await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('skattekonto-payment-order:' || CAST(:c AS text), 0))"), {"c": str(params["c"])})

  existing = await _one(session, "SELECT * FROM payment_orders WHERE company_id = :c AND idempotency_key = :key", {**scope, "key": params["key"]})
  if existing and existing["purpose"] != "skattekonto":
    return _refused("idempotency_mismatch", {"idempotency_key": params["key"], "payment_order_id": str(existing["id"])})
  # A key that was added to an open order (its 'edited' event keeps the key) answers that order: a retried call never adds twice.
  existing = existing or await _one(
    session,
    """
      SELECT po.* FROM payment_orders po
       WHERE po.id = (SELECT e.payment_order_id FROM payment_order_events e
                       WHERE e.company_id = :c AND e.event_type = 'edited' AND e.detail ->> 'idempotency_key' = :key LIMIT 1)
    """,
    {**scope, "key": params["key"]},
  )
  if existing:
    return {"ok": True, "order": pg_row(existing)}

  open_ = await _one(
    session,
    """
      SELECT * FROM payment_orders
       WHERE company_id = :c AND purpose = 'skattekonto' AND requested_execution_date = CAST(CAST(:day AS text) AS date)
         AND status = ANY(CAST(:statuses AS text[]))
       ORDER BY created_at LIMIT 1 FOR UPDATE
    """,
    {**scope, "day": params["day"], "statuses": list(OPEN_SKATTEKONTO_ORDER_STATUSES)},
  )
  return await _add_to_day(session, open_, params) if open_ else await _insert_skattekonto(session, params)


async def _add_to_day(session: AsyncSession, open_: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
  """The day's order nobody signed takes the amount: an approved one goes back to draft first, so the total is approved again, and the
  account and debtor become the ones named now. Claimed for signing or at the bank, the day's order is in payment."""
  if open_["status"] not in ("draft", "approved") or open_["batch_id"] or open_["create_started_at"]:
    details = {"payment_order_id": open_["id"], "status": open_["status"], "requested_execution_date": open_["requested_execution_date"]}
    return _refused("already_in_payment", pg_row(details))
  event = {"c": params["c"], "id": open_["id"], "u": params["u"]}
  if open_["status"] == "approved":
    await session.execute(text("UPDATE payment_orders SET status = 'draft', approved_by = NULL, approved_at = NULL WHERE id = :id"), {"id": open_["id"]})
    await session.execute(
      text("""
        INSERT INTO payment_order_events (company_id, payment_order_id, event_type, from_status, to_status, actor_user_id, detail)
        VALUES (:c, :id, 'unapproved', 'approved', 'draft', :u, jsonb_build_object('reason', 'amount_added'))
      """),
      event,
    )
  order = await _one(
    session,
    """
      UPDATE payment_orders
         SET amount = amount + :amount, cash_account_id = CAST(CAST(:cash AS text) AS uuid), debtor_snapshot = CAST(:debtor AS jsonb),
             reference = :reference
       WHERE id = :id RETURNING *
    """,
    {"id": open_["id"], **{key: params[key] for key in ("amount", "cash", "debtor", "reference")}},
  )
  assert order is not None
  await session.execute(
    text("""
      INSERT INTO payment_order_events (company_id, payment_order_id, event_type, actor_user_id, detail)
      VALUES (:c, :id, 'edited', :u, jsonb_build_object(
        'reason', 'amount_added', 'previous_amount', CAST(:previous AS numeric), 'added_amount', CAST(:added AS numeric),
        'amount', CAST(:total AS numeric), 'idempotency_key', CAST(:key AS text)))
    """),
    {**event, "previous": open_["amount"], "added": params["amount"], "total": order["amount"], "key": params["key"]},
  )
  return {"ok": True, "order": pg_row(order), "merged": {"previous_amount": open_["amount"], "added_amount": params["amount"]}}


async def _insert_skattekonto(session: AsyncSession, params: dict[str, Any]) -> dict[str, Any]:
  try:
    async with session.begin_nested():
      order = await _one(
        session,
        """
          INSERT INTO payment_orders (
            company_id, user_id, purpose, supplier_invoice_id, status, amount, currency, requested_execution_date, cash_account_id,
            debtor_snapshot, payee_type, payee_bankgiro, payee_name, payee_source, payee_check, reference_type, reference, idempotency_key)
          VALUES (:c, :u, 'skattekonto', NULL, 'draft', :amount, 'SEK', CAST(CAST(:day AS text) AS date), CAST(CAST(:cash AS text) AS uuid),
                  CAST(:debtor AS jsonb), 'bankgiro', '50501055', 'Skatteverket', 'skatteverket', 'known', 'ocr', :reference, :key)
          RETURNING *
        """,
        params,
      )
      assert order is not None
      await session.execute(
        text("""
          INSERT INTO payment_order_events (company_id, payment_order_id, event_type, to_status, actor_user_id)
          VALUES (:c, :id, 'created', 'draft', :u)
        """),
        {"c": params["c"], "id": order["id"], "u": params["u"]},
      )
  except DBAPIError as e:
    if pg_error_code(e) == "23505" and _constraint(e) == "uq_payment_orders_open_skattekonto_per_date":
      return _refused("already_in_payment", {})
    raise
  return {"ok": True, "order": pg_row(order)}
