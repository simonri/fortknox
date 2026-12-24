"""Ports of four purchasing RPCs (db_objects: purchasing, python_service) that settle a supplier invoice against an
existing posted verifikat, from their latest bodies in accounted_public_schema.sql:

- `supplier_invoice_settlement_side(p_supplier_invoice_id, p_company_id)` (20260921190300, 20260922090239): which
  side of a voucher settles the invoice. Kontantmetoden with no registration verifikat reads the 19xx credit
  (bank_credit), and on a verifikat that books a purchase the owner's 2018/2893 credit; everything else the 244x debit
  (ap_debit).
- `link_supplier_invoice_to_voucher(...)` (SECURITY DEFINER; 20260921190300 over 20260830140000's FX residual,
  20260615120000's tenant guard and 20260928201200's document dimensions): record the voucher as a payment of the
  invoice, advancing its paid state. On ap_debit, a foreign invoice settled by a plain-kronor voucher books its FX
  residual as a verifikat of its own (3960/7960). One voucher may pay several invoices, never for more than its side;
  `amount` states this invoice's share.
- `attach_supplier_invoice_settlement_voucher(...)` (SECURITY INVOKER; 20260921084700): attach the verifikat that
  paid an already settled (migrated) invoice as the missing supplier_invoice_payments row, touching nothing else.
- `unlink_supplier_invoice_from_voucher(...)` (SECURITY DEFINER; 20261112100000): the undo of a plain link. Deletes the
  payment row and gives the invoice its amount back; the verifikat is never touched.

Each call runs in one savepoint, as the plpgsql function ran in one statement. Refusals are returned as
`{ok: False, code, details?}` in the SQL's order. Aggregates over journal lines and payment rows are the SQL's own
queries; numeric math is Postgres numeric (`ROUND(x * 100) / 100` rounds half away from zero).

Caller: a session with a signed-in user is Accounted's JWT caller ('authenticated'), a session without one the
service role. The FX residual verifikat goes through api.bookkeeping.engine (draft, then commit_entry), never a SQL
insert (PLAN 4.3); the differences from the SQL's commit_journal_entry are the ones DECISIONS.md records for
match_batch_allocate (reconciliation.tests.01).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.rows import pg_error_code
from api.common.business_event_links import link_business_events_to_draft
from api.dimensions.service import coerce_dimensions_bag
from api.supplier_invoices.rpc_common import caller_is_company_member, session_link_basis, session_user_id

_ZERO = Decimal(0)
_ONE = Decimal(1)
_HUNDRED = Decimal(100)
_MILLION = Decimal(1_000_000)
_HALF_ORE = Decimal("0.005")
_FX_BAND = Decimal("0.10")
_FX_RATE_CEILING = Decimal(100000)
_NOTES_MAX = 2000

# The verifikat a payment has of its own: undone by its storno, never by taking the link back.
_PAYMENT_VOUCHER_SOURCES = ("invoice_paid", "invoice_cash_payment", "supplier_invoice_paid", "supplier_invoice_cash_payment", "expense_claim")

_LINKABLE = ("registered", "approved", "overdue", "partially_paid")

_CUTOFF_POSTED = """
  SELECT 1
    FROM kontantmetod_cutoff_entries k
    JOIN journal_entries cje ON cje.id = k.journal_entry_id
    JOIN fiscal_periods fp ON fp.id = k.fiscal_period_id
   WHERE k.company_id = CAST(:c AS uuid)
     AND k.kind = 'payable'
     AND cje.status = 'posted'
     AND fp.period_end >= CAST(:voucher_date AS date)
     AND fp.period_end >= CAST(:invoice_date AS date)
   LIMIT 1
"""


_SIDE_SQL = """
  SELECT (COALESCE(cs.accounting_method, 'accrual') = 'cash' AND si.registration_journal_entry_id IS NULL) AS cash_unbooked
    FROM supplier_invoices si
    LEFT JOIN company_settings cs ON cs.company_id = si.company_id
   WHERE si.id = CAST(:id AS uuid) AND si.company_id = CAST(:c AS uuid)
"""


_PAIR_SQL = """
  SELECT 1 FROM supplier_invoice_payments
   WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:si AS uuid) AND journal_entry_id = CAST(:je AS uuid)
"""


# supplier_invoice_voucher_books_purchase: the verifikat debits a class 4-7 account, or an account the invoice's own rows
# are booked on (19xx aside).
_BOOKS_PURCHASE_SQL = """
  SELECT 1
    FROM journal_entry_lines l
   WHERE l.journal_entry_id = CAST(:je AS uuid)
     AND l.debit_amount > 0
     AND (LEFT(l.account_number, 1) IN ('4', '5', '6', '7')
          OR (l.account_number NOT LIKE '19%'
              AND l.account_number IN (SELECT it.account_number FROM supplier_invoice_items it WHERE it.supplier_invoice_id = CAST(:si AS uuid))))
   LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class _EventLinks:
  """p_event_ids and p_event_mode: the posting port's business events for the verifikat the function posts."""

  ids: Iterable[UUID | str | None] | None
  mode: str | None


def _settlement_line(bank_side: bool, books_purchase: bool) -> str:
  """supplier_invoice_settlement_line: the predicate over `l` for the lines the invoice settles against."""
  if not bank_side:
    return "l.account_number LIKE '244%'"
  return "(l.account_number LIKE '19%' OR l.account_number IN ('2018', '2893'))" if books_purchase else "l.account_number LIKE '19%'"


async def _voucher_books_purchase(session: AsyncSession, entry_id: str | None, invoice_id: str | None) -> bool:
  return await _one(session, _BOOKS_PURCHASE_SQL, {"je": entry_id, "si": invoice_id}) is not None


def _sek_line(account: str | None, debit: Decimal, credit: Decimal, description: str, dims: dict[str, str]) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "currency": "SEK", "line_description": description, "dimensions": dims}


def _round2(value: Decimal) -> Decimal:
  """`ROUND(x * 100) / 100` on numeric."""
  return (value * _HUNDRED).quantize(_ONE, rounding=ROUND_HALF_UP) / _HUNDRED


def _round6(value: Decimal) -> Decimal:
  """`ROUND(x * 1000000) / 1000000` on numeric."""
  return (value * _MILLION).quantize(_ONE, rounding=ROUND_HALF_UP) / _MILLION


def _dec(value: Any) -> Decimal:
  return value if isinstance(value, Decimal) else Decimal(str(value))


def _refusal(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


def _str(value: Any) -> str | None:
  return None if value is None else str(value)


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  row = (await session.execute(text(sql), params)).mappings().first()
  return dict(row) if row is not None else None


async def _lock_voucher(session: AsyncSession, journal_entry_id: str | None) -> None:
  """The advisory key both link and attach take before the invoice row lock, in that order."""
  await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtextextended('si-settlement-voucher:' || COALESCE(CAST(:je AS text), ''), 0))"), {"je": journal_entry_id}
  )


async def _cutoff_posted(session: AsyncSession, company: str, voucher_date: Any, invoice_date: Any) -> bool:
  found = await _one(session, _CUTOFF_POSTED, {"c": company, "voucher_date": voucher_date, "invoice_date": invoice_date})
  return found is not None


async def supplier_invoice_settlement_side(session: AsyncSession, supplier_invoice_id: UUID | str, company_id: UUID | str) -> dict[str, str] | None:
  """The one row `{settlement_side, account_prefix, entry_side}`, or None for an invoice the company does not have.
  SECURITY INVOKER under the supplier_invoices read policy: a signed-in caller outside the company gets no row."""
  if session_user_id(session) is not None and not await caller_is_company_member(session, company_id):
    return None
  row = await _one(
    session,
    _SIDE_SQL,
    {"id": str(supplier_invoice_id), "c": str(company_id)},
  )
  if row is None:
    return None
  if row["cash_unbooked"]:
    return {"settlement_side": "bank_credit", "account_prefix": "19", "entry_side": "credit"}
  return {"settlement_side": "ap_debit", "account_prefix": "244", "entry_side": "debit"}


async def link_supplier_invoice_to_voucher(
  session: AsyncSession,
  supplier_invoice_id: UUID | str | None,
  journal_entry_id: UUID | str | None,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
  amount: Decimal | float | None = None,
  event_ids: Iterable[UUID | str | None] | None = None,
  event_mode: str | None = None,
  link_basis: str | None = "user_confirmed",
) -> dict[str, Any]:
  """`amount`: the share of the voucher that pays this invoice, in the invoice's currency; without it all the voucher has
  left must fit inside the invoice's remainder. `event_ids`: the posting port's events, linked to the FX residual."""
  async with session.begin_nested():
    return await _link(
      session,
      _str(supplier_invoice_id),
      _str(journal_entry_id),
      _str(user_id),
      str(company_id),
      notes,
      amount,
      _EventLinks(event_ids, event_mode),
      link_basis,
    )


async def _link(
  session: AsyncSession,
  invoice_id: str | None,
  entry_id: str | None,
  user_id: str | None,
  company: str,
  notes: str | None,
  amount: Decimal | float | None,
  events: _EventLinks,
  link_basis: str | None,
) -> dict[str, Any]:
  acting_user = user_id
  caller = session_user_id(session)
  if caller is not None:
    if not await caller_is_company_member(session, company):
      return _refusal("LINK_SI_VOUCHER_INVOICE_NOT_FOUND")
    # The session's user is authoritative: user_id cannot point the payment row at someone else.
    acting_user = str(caller)

  if notes is not None and len(notes) > _NOTES_MAX:
    return _refusal("LINK_SI_VOUCHER_NOTES_TOO_LONG", {"max_length": _NOTES_MAX, "length": len(notes)})

  share: Decimal | None = None
  if amount is not None:
    stated = _dec(amount)
    share = stated if stated.is_nan() else _round2(stated)
    if share.is_nan() or share <= 0:
      return _refusal("LINK_SI_VOUCHER_AMOUNT_INVALID", {"amount": amount})

  await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": company})
  await _lock_voucher(session, entry_id)

  invoice = await _one(
    session, "SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"id": invoice_id, "c": company}
  )
  if invoice is None:
    return _refusal("LINK_SI_VOUCHER_INVOICE_NOT_FOUND")
  if invoice["status"] not in _LINKABLE:
    return _refusal("LINK_SI_VOUCHER_INVOICE_FULLY_PAID", {"status": invoice["status"]})

  if invoice["remaining_amount"] is not None:
    remaining = _dec(invoice["remaining_amount"])
  else:
    remaining = _dec(invoice["total"]) - _dec(invoice["paid_amount"] or 0)
  if remaining <= _HALF_ORE:
    return _refusal("LINK_SI_VOUCHER_INVOICE_FULLY_PAID")

  voucher = await _one(session, "SELECT * FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": entry_id, "c": company})
  if voucher is None:
    return _refusal("LINK_SI_VOUCHER_VOUCHER_NOT_FOUND")
  if voucher["status"] != "posted":
    return _refusal("LINK_SI_VOUCHER_NOT_POSTED", {"status": voucher["status"]})

  side = await _one(
    session,
    _SIDE_SQL,
    {"id": invoice_id, "c": company},
  )
  bank_side = side is not None and bool(side["cash_unbooked"])
  settlement_side = "bank_credit" if bank_side else "ap_debit"
  side_amount = "l.credit_amount" if bank_side else "l.debit_amount"
  no_side_code = "LINK_SI_VOUCHER_NO_BANK_CREDIT" if bank_side else "LINK_SI_VOUCHER_NO_AP_DEBIT"

  if voucher["source_type"] in ("opening_balance", "storno"):
    return _refusal(no_side_code, {"source_type": voucher["source_type"]})

  # A purchase the owner paid privately credits the owner's funds (2018, 2893), not 19xx. That credit counts only on a
  # verifikat that books a purchase, so an owner's deposit or loan is never a payment.
  owner_paid = bank_side and await _voucher_books_purchase(session, entry_id, invoice_id)
  invoice_currency = invoice["currency"] or "SEK"
  settlement_line = _settlement_line(bank_side, owner_paid)
  line_params = {"je": entry_id, "cur": invoice_currency}
  fx_fallback = False
  fx_settled = False
  fx_diff = _ZERO
  sek_side_total = _ZERO
  payment_rate: Decimal | None = None

  if invoice_currency == "SEK":
    sums = await _one(
      session,
      f"""
        SELECT COALESCE(SUM({side_amount}), 0) AS matched, MAX(l.currency) AS line_currency
          FROM journal_entry_lines l
         WHERE l.journal_entry_id = CAST(:je AS uuid) AND {settlement_line} AND {side_amount} > 0
      """,
      line_params,
    )
    assert sums is not None
    matched_total = _dec(sums["matched"])
    line_currency = sums["line_currency"]
  else:
    sums = await _one(
      session,
      f"""
        SELECT
          COALESCE(SUM(ABS(l.amount_in_currency)) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL), 0) AS matched,
          MAX(l.currency) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL) AS line_currency,
          COUNT(*) FILTER (WHERE l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AS unreadable_count,
          MIN(l.currency) FILTER (WHERE l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AS unreadable_currency,
          COUNT(*) FILTER (WHERE l.currency = :cur AND l.amount_in_currency IS NOT NULL) AS readable_count,
          COALESCE(SUM({side_amount}) FILTER (WHERE COALESCE(l.currency, 'SEK') = 'SEK'), 0) AS sek_side_total,
          COUNT(*) FILTER (
            WHERE (l.currency IS DISTINCT FROM :cur OR l.amount_in_currency IS NULL) AND COALESCE(l.currency, 'SEK') <> 'SEK'
          ) AS foreign_label_count
          FROM journal_entry_lines l
         WHERE l.journal_entry_id = CAST(:je AS uuid) AND {settlement_line} AND {side_amount} > 0
      """,
      line_params,
    )
    assert sums is not None
    matched_total = _dec(sums["matched"])
    line_currency = sums["line_currency"]
    sek_side_total = _dec(sums["sek_side_total"])
    if sums["unreadable_count"] > 0:
      # The kronor behind a part of a foreign invoice are not in the books: a share would book a kursdifferens on a guess.
      if share is not None:
        return _refusal(
          "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
          {"invoice_currency": invoice["currency"], "line_currency": sums["unreadable_currency"], "reason": "amount_needs_invoice_currency"},
        )
      rate = invoice["exchange_rate"]
      if sums["readable_count"] == 0 and sums["foreign_label_count"] == 0 and sek_side_total > 0 and rate is not None and 0 < rate < _FX_RATE_CEILING:
        sek_side_total = _round2(sek_side_total)
        booked_sek = _round2(remaining * _dec(rate))
        if abs(sek_side_total - booked_sek) > booked_sek * _FX_BAND:
          return _refusal(
            "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
            {
              "invoice_currency": invoice["currency"],
              "line_currency": sums["unreadable_currency"],
              "reason": "fx_deviation_too_large",
              "expected_sek": booked_sek,
              "voucher_sek": sek_side_total,
            },
          )
        fx_fallback = True
        # A residual verifikat is due only where a skuld was carried at the invoice rate: the ap_debit side.
        fx_settled = settlement_side == "ap_debit"
        fx_diff = _round2(booked_sek - sek_side_total)
        matched_total = _round2(remaining)
        if fx_settled:
          payment_rate = _round6(sek_side_total / remaining)
      else:
        return _refusal("LINK_SI_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "line_currency": sums["unreadable_currency"]})

  matched_total = _round2(matched_total)
  if matched_total <= 0:
    return _refusal(no_side_code)

  # Label guard: a counterparty discriminator on the resolved currency of both sides.
  if (line_currency if line_currency is not None else invoice_currency) != invoice_currency:
    return _refusal("LINK_SI_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "line_currency": line_currency})

  if settlement_side == "bank_credit":
    if await _cutoff_posted(session, company, voucher["entry_date"], invoice["invoice_date"]):
      return _refusal("LINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED", {"voucher_date": _str(voucher["entry_date"]), "invoice_date": _str(invoice["invoice_date"])})

  # Capacity, on both sides: what the settlement side has left after the rows other invoices already point at it,
  # whichever path wrote them. This invoice's own row is left to the already-linked guard below.
  used_row = await _one(
    session,
    """
      SELECT COALESCE(SUM(p.amount) FILTER (WHERE COALESCE(p.currency, 'SEK') = :cur), 0) AS used,
             COUNT(*) FILTER (WHERE COALESCE(p.currency, 'SEK') <> :cur) AS used_other_currency,
             COUNT(*) AS used_rows
        FROM supplier_invoice_payments p
       WHERE p.company_id = CAST(:c AS uuid) AND p.journal_entry_id = CAST(:je AS uuid) AND p.supplier_invoice_id <> CAST(:si AS uuid)
    """,
    {"cur": invoice_currency, "c": company, "je": entry_id, "si": invoice_id},
  )
  assert used_row is not None
  if fx_fallback and used_row["used_rows"] > 0:
    return _refusal("LINK_SI_VOUCHER_FULLY_ALLOCATED", {"linked_rows": used_row["used_rows"]})
  if used_row["used_other_currency"] > 0:
    return _refusal("LINK_SI_VOUCHER_CURRENCY_MISMATCH", {"invoice_currency": invoice["currency"], "reason": "voucher_settles_other_currency"})
  used = _round2(_dec(used_row["used"]))
  side_total = matched_total
  if side_total - used <= _HALF_ORE:
    return _refusal("LINK_SI_VOUCHER_FULLY_ALLOCATED", {settlement_side: side_total, "already_linked": used})
  # From here on matched_total is what the voucher has left.
  matched_total = _round2(side_total - used)

  if share is None:
    # No stated share: nothing is split on a guess, so what the voucher has left must fit inside the remainder.
    if matched_total > remaining + _HALF_ORE:
      return _refusal("LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {settlement_side: matched_total, "remaining": _round2(remaining)})
  else:
    if share > remaining + _HALF_ORE:
      return _refusal("LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING", {"amount": share, "remaining": _round2(remaining)})
    if share > matched_total + _HALF_ORE:
      return _refusal(
        "LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
        {"amount": share, "available": matched_total, settlement_side: side_total, "already_linked": used},
      )

  already = await _one(
    session,
    _PAIR_SQL,
    {"c": company, "si": invoice_id, "je": entry_id},
  )
  if already is not None:
    return _refusal("LINK_SI_VOUCHER_ALREADY_LINKED")

  fx_entry_id: str | None = None
  fx_voucher_number: int | None = None
  if fx_settled and abs(fx_diff) > _HALF_ORE:
    fx = await _book_fx_residual(session, company, acting_user, invoice, voucher, entry_id, invoice_currency, fx_diff, events)
    if "code" in fx:
      return fx
    fx_entry_id, fx_voucher_number = fx["id"], fx["voucher_number"]

  payment_amount = min(share if share is not None else matched_total, matched_total, _round2(remaining))
  new_remaining = max(_ZERO, _round2(remaining - payment_amount))
  new_paid = _round2(_dec(invoice["paid_amount"] or 0) + payment_amount)
  fully_paid = new_remaining <= _HALF_ORE
  new_status = "paid" if fully_paid else "partially_paid"

  await session.execute(
    text("""
      UPDATE supplier_invoices
         SET status = :status,
             paid_at = CASE WHEN :full THEN ((CAST(:d AS date)::timestamp + interval '12 hours') AT TIME ZONE 'UTC') ELSE paid_at END,
             paid_amount = :paid,
             remaining_amount = :remaining,
             updated_at = now()
       WHERE id = CAST(:id AS uuid)
    """),
    {"status": new_status, "full": fully_paid, "d": voucher["entry_date"], "paid": new_paid, "remaining": new_remaining, "id": invoice_id},
  )
  payment_id = (
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments
          (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, payment_exchange_rate, journal_entry_id, transaction_id, notes,
           link_basis, link_evidence)
        VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:si AS uuid), CAST(:d AS date), :amount, :cur, :rate, CAST(:je AS uuid), NULL, :notes,
                :basis, NULL)
        RETURNING id
      """),
      {
        "u": acting_user,
        "c": company,
        "si": invoice_id,
        "d": voucher["entry_date"],
        "amount": payment_amount,
        "cur": invoice_currency,
        "rate": payment_rate,
        "je": entry_id,
        "notes": notes,
        "basis": await session_link_basis(session, link_basis),
      },
    )
  ).scalar_one()

  return {
    "ok": True,
    "payment_id": str(payment_id),
    "invoice_status": new_status,
    "paid_amount": new_paid,
    "remaining_amount": new_remaining,
    "payment_amount": payment_amount,
    "journal_entry_id": entry_id,
    "currency": invoice_currency,
    "settlement_side": settlement_side,
    "voucher_remaining": _round2(matched_total - payment_amount),
    "fx_settled_sek": sek_side_total if fx_settled else None,
    "fx_residual_sek": fx_diff if fx_settled else None,
    "fx_journal_entry_id": fx_entry_id,
    "fx_voucher_number": fx_voucher_number,
  }


async def _book_fx_residual(
  session: AsyncSession,
  company: str,
  acting_user: str | None,
  invoice: dict[str, Any],
  voucher: dict[str, Any],
  entry_id: str | None,
  invoice_currency: str,
  fx_diff: Decimal,
  events: _EventLinks,
) -> dict[str, Any]:
  """The FX residual as its own verifikat, after every guard. Supplier polarity per match_batch_allocate: paid less
  SEK than booked is a gain (Dr 244x / Cr 3960), paid more a loss (Dr 7960 / Cr 244x)."""
  fx_account_row = await _one(
    session,
    """
      SELECT l.account_number FROM journal_entry_lines l
       WHERE l.journal_entry_id = CAST(:je AS uuid) AND l.account_number LIKE '244%' AND l.debit_amount > 0
       ORDER BY l.debit_amount DESC, l.account_number ASC
       LIMIT 1
    """,
    {"je": entry_id},
  )
  fx_account = fx_account_row["account_number"] if fx_account_row is not None else None

  period = await _one(
    session,
    """
      SELECT fp.id, fp.is_closed, fp.locked_at FROM fiscal_periods fp
       WHERE fp.company_id = CAST(:c AS uuid) AND CAST(:d AS date) BETWEEN fp.period_start AND fp.period_end
       ORDER BY fp.period_start DESC
       LIMIT 1
    """,
    {"c": company, "d": voucher["entry_date"]},
  )
  if period is None:
    return _refusal(
      "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      {"invoice_currency": invoice["currency"], "reason": "fx_residual_no_fiscal_period", "entry_date": _str(voucher["entry_date"])},
    )
  if period["is_closed"] or period["locked_at"] is not None:
    return _refusal(
      "LINK_SI_VOUCHER_CURRENCY_MISMATCH",
      {"invoice_currency": invoice["currency"], "reason": "fx_residual_period_locked", "fiscal_period_id": str(period["id"])},
    )

  number_short = (invoice["supplier_invoice_number"] or "")[:32]
  doc_dims = coerce_dimensions_bag(invoice["default_dimensions"]) or {}
  payable_text = f"Leverantörsfaktura {number_short} ({invoice_currency})"
  if fx_diff > 0:
    lines = [
      _sek_line(fx_account, fx_diff, _ZERO, payable_text, doc_dims),
      _sek_line("3960", _ZERO, fx_diff, f"Valutakursvinst {number_short}", doc_dims),
    ]
  else:
    loss = abs(fx_diff)
    lines = [
      _sek_line("7960", loss, _ZERO, f"Valutakursförlust {number_short}", doc_dims),
      _sek_line(fx_account, _ZERO, loss, payable_text, doc_dims),
    ]
  draft = await engine.create_draft_entry(
    session,
    company,
    str(acting_user),
    {
      "fiscal_period_id": str(period["id"]),
      "entry_date": _str(voucher["entry_date"]),
      "description": f"Valutakursdifferens leverantörsfaktura {number_short}",
      "source_type": "supplier_invoice_paid",
      # The SQL inserted series 'A' outright; it never read the per-source-type default.
      "voucher_series": "A",
      "lines": lines,
    },
    # The SQL copied the invoice's stored bag (coerced); no registry validation ran on it.
    replay_dimensions=True,
  )
  # The posting port's purchase.paid, linked before the number is drawn.
  await link_business_events_to_draft(session, company, str(draft["id"]), events.ids, "produced", events.mode)
  committed = await engine.commit_entry(session, company, str(acting_user), str(draft["id"]), function_commit=True)
  return {"id": str(draft["id"]), "voucher_number": committed["voucher_number"]}


async def attach_supplier_invoice_settlement_voucher(
  session: AsyncSession,
  supplier_invoice_id: UUID | str | None,
  journal_entry_id: UUID | str | None,
  user_id: UUID | str | None,
  company_id: UUID | str,
  notes: str | None = None,
  dry_run: bool | None = False,
  link_basis: str | None = "user_confirmed",
) -> dict[str, Any]:
  async with session.begin_nested():
    return await _attach(session, _str(supplier_invoice_id), _str(journal_entry_id), _str(user_id), str(company_id), notes, dry_run, link_basis)


async def _attach(
  session: AsyncSession,
  invoice_id: str | None,
  entry_id: str | None,
  user_id: str | None,
  company: str,
  notes: str | None,
  dry_run: bool | None,
  link_basis: str | None,
) -> dict[str, Any]:
  caller = session_user_id(session)
  # The session's user is authoritative, so user_id cannot point the row at someone else.
  acting_user = str(caller) if caller is not None else user_id
  # An explicit None fails safe: nothing is written and the result says so.
  is_dry_run = True if dry_run is None else dry_run

  if notes is not None and len(notes) > _NOTES_MAX:
    return _refusal("ATTACH_SI_SETTLEMENT_NOTES_TOO_LONG", {"max_length": _NOTES_MAX, "length": len(notes)})

  # SECURITY INVOKER: the company lock refuses a signed-in caller who cannot write the company (insufficient_privilege),
  # which answers like a missing invoice.
  try:
    async with session.begin_nested():
      await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": company})
  except DBAPIError as e:
    if pg_error_code(e) == "42501":
      return _refusal("ATTACH_SI_SETTLEMENT_INVOICE_NOT_FOUND")
    raise
  await _lock_voucher(session, entry_id)

  invoice = await _one(
    session, "SELECT * FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE", {"id": invoice_id, "c": company}
  )
  if invoice is None:
    return _refusal("ATTACH_SI_SETTLEMENT_INVOICE_NOT_FOUND")

  voucher = await _one(
    session,
    "SELECT id, status, source_type, entry_date, reversed_by_id FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": entry_id, "c": company},
  )
  if voucher is None:
    return _refusal("ATTACH_SI_SETTLEMENT_VOUCHER_NOT_FOUND")

  pair = await _one(
    session,
    _PAIR_SQL,
    {"c": company, "si": invoice_id, "je": entry_id},
  )
  if pair is not None:
    return _refusal("ATTACH_SI_SETTLEMENT_ALREADY_LINKED")

  if invoice["is_credit_note"]:
    return _refusal("ATTACH_SI_SETTLEMENT_CREDIT_NOTE_UNSUPPORTED")
  if invoice["status"] not in ("paid", "partially_paid"):
    return _refusal("ATTACH_SI_SETTLEMENT_NOT_SETTLED", {"status": invoice["status"]})
  if (invoice["currency"] or "SEK") != "SEK":
    return _refusal("ATTACH_SI_SETTLEMENT_CURRENCY_UNSUPPORTED", {"invoice_currency": invoice["currency"]})
  if voucher["status"] != "posted":
    return _refusal("ATTACH_SI_SETTLEMENT_NOT_POSTED", {"status": voucher["status"]})
  if voucher["reversed_by_id"] is not None:
    return _refusal("ATTACH_SI_SETTLEMENT_VOUCHER_NOT_ELIGIBLE", {"reason": "reversed"})
  if voucher["source_type"] in ("opening_balance", "storno"):
    return _refusal("ATTACH_SI_SETTLEMENT_VOUCHER_NOT_ELIGIBLE", {"reason": "source_type", "source_type": voucher["source_type"]})

  # A closed or locked period is no refusal (the row is reskontra); a posted payable cut-off it would contradict is.
  if await _cutoff_posted(session, company, voucher["entry_date"], invoice["invoice_date"]):
    return _refusal("ATTACH_SI_SETTLEMENT_CUTOFF_ALREADY_POSTED", {"voucher_date": _str(voucher["entry_date"]), "invoice_date": _str(invoice["invoice_date"])})

  settled = _round2(_dec(invoice["total"] or 0) if invoice["status"] == "paid" else _dec(invoice["paid_amount"] or 0))
  explained_row = await _one(
    session,
    "SELECT COALESCE(SUM(amount), 0) AS s FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:si AS uuid)",
    {"c": company, "si": invoice_id},
  )
  assert explained_row is not None
  explained = _round2(_dec(explained_row["s"]))
  unexplained = _round2(settled - explained)
  if unexplained <= _HALF_ORE:
    return _refusal("ATTACH_SI_SETTLEMENT_NOTHING_TO_EXPLAIN", {"settled": settled, "explained": explained})

  method_row = await _one(session, "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company})
  method = (method_row["accounting_method"] if method_row is not None else None) or "accrual"
  if method == "cash":
    matched_sql = """
      SELECT COALESCE(SUM(credit_amount), 0) AS m FROM journal_entry_lines
       WHERE journal_entry_id = CAST(:je AS uuid) AND account_number LIKE '19%' AND credit_amount > 0
    """
  else:
    matched_sql = """
      SELECT COALESCE(SUM(debit_amount), 0) AS m FROM journal_entry_lines
       WHERE journal_entry_id = CAST(:je AS uuid) AND account_number LIKE '244%' AND debit_amount > 0
    """
  matched_row = await _one(session, matched_sql, {"je": entry_id})
  assert matched_row is not None
  matched = _round2(_dec(matched_row["m"]))
  if matched <= 0:
    return _refusal("ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE", {"accounting_method": method, "expected": "19xx credit" if method == "cash" else "244x debit"})

  other_currency = await _one(
    session,
    """
      SELECT 1 FROM supplier_invoice_payments
       WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) AND COALESCE(currency, 'SEK') <> 'SEK'
       LIMIT 1
    """,
    {"c": company, "je": entry_id},
  )
  if other_currency is not None:
    return _refusal("ATTACH_SI_SETTLEMENT_VOUCHER_CURRENCY_UNSUPPORTED")

  used_row = await _one(
    session,
    "SELECT COALESCE(SUM(amount), 0) AS u FROM supplier_invoice_payments WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid)",
    {"c": company, "je": entry_id},
  )
  assert used_row is not None
  used = _round2(_dec(used_row["u"]))
  capacity = _round2(matched - used)
  if unexplained > capacity + _HALF_ORE:
    return _refusal(
      "ATTACH_SI_SETTLEMENT_EXCEEDS_VOUCHER", {"unexplained": unexplained, "voucher_settlement_side": matched, "already_attached": used, "capacity": capacity}
    )

  payment_id: str | None = None
  if not is_dry_run:
    # The fixed prefix marks every row this function wrote, so one run can be found and undone with a single DELETE.
    marker = "settlement-evidence" if notes is None else f"settlement-evidence: {notes}"
    payment_id = str(
      (
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_payments
              (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id, notes, link_basis, link_evidence)
            VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:si AS uuid), CAST(:d AS date), :amount, 'SEK', CAST(:je AS uuid), NULL, :notes, :basis, NULL)
            RETURNING id
          """),
          {
            "u": acting_user,
            "c": company,
            "si": invoice_id,
            "d": voucher["entry_date"],
            "amount": unexplained,
            "je": entry_id,
            "notes": marker,
            "basis": await session_link_basis(session, link_basis),
          },
        )
      ).scalar_one()
    )

  return {
    "ok": True,
    "dry_run": is_dry_run,
    "payment_id": payment_id,
    "supplier_invoice_id": invoice_id,
    "journal_entry_id": entry_id,
    "payment_date": _str(voucher["entry_date"]),
    "amount": unexplained,
    "settled": settled,
    "explained_before": explained,
    "voucher_settlement_side": matched,
    "voucher_capacity_after": _round2(capacity - unexplained),
  }


async def unlink_supplier_invoice_from_voucher(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str | None,
  supplier_invoice_id: UUID | str | None,
  payment_id: UUID | str | None,
) -> dict[str, Any]:
  async with session.begin_nested():
    return await _unlink(session, str(company_id), _str(user_id), _str(supplier_invoice_id), _str(payment_id))


_PAYMENT_ROW = "p.id = CAST(:p AS uuid) AND p.company_id = CAST(:c AS uuid) AND p.supplier_invoice_id = CAST(:si AS uuid)"


async def _unlink_refusal(
  session: AsyncSession, company: str, invoice: dict[str, Any], payment: dict[str, Any], voucher: dict[str, Any] | None
) -> dict[str, Any] | None:
  """Everything that is not a plain link, in the SQL's order."""
  if payment["transaction_id"] is not None:
    return _refusal("UNLINK_SI_VOUCHER_NOT_A_LINK", {"reason": "bank_transaction"})
  if voucher is None:
    return _refusal("UNLINK_SI_VOUCHER_NOT_A_LINK", {"reason": "no_voucher"})

  # A kvittning: its storno (reverse_counterparty_setoff) is what gives both invoices back.
  if voucher["source_type"] == "counterparty_setoff" or await _one(
    session,
    "SELECT 1 FROM counterparty_setoffs WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_payment_id = :p",
    {"c": company, "p": payment["id"]},
  ):
    return _refusal("UNLINK_SI_VOUCHER_SETOFF")

  # A row attach_supplier_invoice_settlement_voucher wrote never moved paid_amount.
  if (payment["notes"] or "").startswith("settlement-evidence"):
    return _refusal("UNLINK_SI_VOUCHER_SETTLEMENT_EVIDENCE")

  if voucher["source_type"] in _PAYMENT_VOUCHER_SOURCES or invoice["payment_journal_entry_id"] == payment["journal_entry_id"]:
    return _refusal(
      "UNLINK_SI_VOUCHER_PAYMENT_VOUCHER",
      {"source_type": voucher["source_type"], "voucher_series": voucher["voucher_series"], "voucher_number": voucher["voucher_number"]},
    )

  # A foreign link may have booked a kursdifferens verifikat (3960/7960) beside the row, which is not undone here.
  if (invoice["currency"] or "SEK") != "SEK" or (payment["currency"] or "SEK") != "SEK" or payment["payment_exchange_rate"] is not None:
    return _refusal("UNLINK_SI_VOUCHER_FOREIGN_CURRENCY", {"invoice_currency": invoice["currency"], "payment_currency": payment["currency"]})

  if invoice["status"] not in ("paid", "partially_paid"):
    return _refusal("UNLINK_SI_VOUCHER_INVOICE_NOT_SETTLED", {"status": invoice["status"]})

  # A posted payable cut-off counted the invoice as paid; it is corrected first.
  if await _cutoff_posted(session, company, payment["payment_date"], invoice["invoice_date"]):
    return _refusal("UNLINK_SI_VOUCHER_CUTOFF_ALREADY_POSTED", {"payment_date": _str(payment["payment_date"]), "invoice_date": _str(invoice["invoice_date"])})
  return None


async def _unlink(session: AsyncSession, company: str, user_id: str | None, invoice_id: str | None, payment_id: str | None) -> dict[str, Any]:
  acting_user = user_id
  caller = session_user_id(session)
  if caller is not None:
    if not await caller_is_company_member(session, company):
      return _refusal("UNLINK_SI_VOUCHER_NOT_FOUND")
    acting_user = str(caller)

  if payment_id is None or invoice_id is None:
    return _refusal("UNLINK_SI_VOUCHER_NOT_FOUND")

  await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": company})

  # The verifikat the row points at names the advisory lock, so it is read once before the locks and checked under them.
  ids = {"p": payment_id, "c": company, "si": invoice_id}
  before = await _one(session, f"SELECT p.journal_entry_id FROM supplier_invoice_payments p WHERE {_PAYMENT_ROW}", ids)
  if before is None:
    return _refusal("UNLINK_SI_VOUCHER_NOT_FOUND")
  await _lock_voucher(session, _str(before["journal_entry_id"]))

  invoice = await _one(
    session,
    """
      SELECT si.*, si.due_date < public.stockholm_today() AS past_due
        FROM supplier_invoices si WHERE si.id = CAST(:si AS uuid) AND si.company_id = CAST(:c AS uuid) FOR UPDATE
    """,
    {"si": invoice_id, "c": company},
  )
  if invoice is None:
    return _refusal("UNLINK_SI_VOUCHER_NOT_FOUND")
  payment = await _one(session, f"SELECT p.*, to_jsonb(p)::text AS old_state FROM supplier_invoice_payments p WHERE {_PAYMENT_ROW} FOR UPDATE", ids)
  if payment is None or payment["journal_entry_id"] != before["journal_entry_id"]:
    return _refusal("UNLINK_SI_VOUCHER_NOT_FOUND")

  voucher = await _one(
    session,
    "SELECT source_type, voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:je AS uuid) AND company_id = CAST(:c AS uuid)",
    {"je": _str(payment["journal_entry_id"]), "c": company},
  )
  refusal = await _unlink_refusal(session, company, invoice, payment, voucher)
  if refusal is not None:
    return refusal
  assert voucher is not None

  # The link added the row's amount to paid_amount and took it off remaining_amount; this takes it back the same way,
  # never below zero paid and never more left than the invoice's total.
  amount = _round2(_dec(payment["amount"] or 0))
  total = _dec(invoice["total"] or 0)
  paid = _dec(invoice["paid_amount"] or 0)
  remaining = _dec(invoice["remaining_amount"]) if invoice["remaining_amount"] is not None else total - paid
  new_paid = max(_ZERO, _round2(paid - amount))
  new_remaining = min(_round2(total), _round2(remaining + amount))
  if new_paid > 0:
    new_status = "partially_paid"
  elif invoice["past_due"] and not invoice["is_credit_note"]:
    new_status = "overdue"
  else:
    new_status = "approved" if invoice["approved_at"] is not None else "registered"

  # Fires unsettle_payment_order_on_supplier_payment_delete for a bank payment order this row had settled.
  await session.execute(text(f"DELETE FROM supplier_invoice_payments p WHERE {_PAYMENT_ROW}"), ids)
  await session.execute(
    text("""
      UPDATE supplier_invoices
         SET status = :status, paid_at = NULL, paid_amount = :paid, remaining_amount = :remaining, updated_at = now()
       WHERE id = CAST(:si AS uuid) AND company_id = CAST(:c AS uuid)
    """),
    {"status": new_status, "paid": new_paid, "remaining": new_remaining, "si": invoice_id, "c": company},
  )

  # The bank row stays reconciled to the verifikat but no longer says it paid this invoice. One that another of the
  # invoice's payment rows was booked from keeps its tag.
  cleared = await session.execute(
    text("""
      UPDATE transactions t
         SET supplier_invoice_id = NULL
       WHERE t.company_id = CAST(:c AS uuid)
         AND t.supplier_invoice_id = CAST(:si AS uuid)
         AND t.journal_entry_id = :je
         AND NOT EXISTS (
           SELECT 1 FROM supplier_invoice_payments o
            WHERE o.company_id = CAST(:c AS uuid) AND o.supplier_invoice_id = CAST(:si AS uuid) AND o.transaction_id = t.id)
      RETURNING t.id
    """),
    {"c": company, "si": invoice_id, "je": payment["journal_entry_id"]},
  )
  cleared_tags = len(cleared.all())

  # A document the link anchored on the posted verifikat is never moved (BFL 5 kap 6 §); the caller is told.
  document_on_voucher = (
    await _one(
      session,
      "SELECT 1 FROM document_attachments WHERE id = :d AND company_id = CAST(:c AS uuid) AND journal_entry_id = :je",
      {"d": invoice["document_id"], "c": company, "je": payment["journal_entry_id"]},
    )
    is not None
  )

  number = f"{voucher['voucher_series'] or ''}{_str(voucher['voucher_number']) or ''}"
  await session.execute(
    text("""
      INSERT INTO audit_log
        (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
      VALUES (CAST(:owner AS uuid), CAST(:c AS uuid), 'DELETE', 'supplier_invoice_payments', CAST(:p AS uuid), CAST(:actor AS uuid),
              CAST(:old_state AS jsonb), NULL, :description,
              COALESCE(nullif(current_setting('app.actor_type', true), ''), 'user'), nullif(current_setting('app.actor_label', true), ''))
    """),
    {
      "owner": acting_user or _str(payment["user_id"]),
      "c": company,
      "p": payment_id,
      "actor": acting_user,
      "old_state": payment["old_state"],
      "description": f"Unlinked verifikat {number} from supplier invoice (unlink_supplier_invoice_from_voucher)",
    },
  )

  return {
    "ok": True,
    "payment_id": str(payment["id"]),
    "journal_entry_id": _str(payment["journal_entry_id"]),
    "unlinked_amount": amount,
    "invoice_status": new_status,
    "paid_amount": new_paid,
    "remaining_amount": new_remaining,
    "cleared_transaction_tags": cleared_tags,
    "document_on_voucher": document_on_voucher,
  }
