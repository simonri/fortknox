"""Bulk-book N bank transactions into one combined verifikat (samlingsverifikation per BFL 5 kap 6 §) (port of
src/lib/transactions/bulk-book.ts at the f55bc8614 pin, and of its RPC bulk_book_transactions, db_objects: banking,
python_service). Three paths, exactly one per call:

  1. existing_journal_entry_id: link the rows to an already-posted voucher (no new entry; the voucher's bank net must
     equal the row sum, measured on the ledgers the rows settle on: bank_net_account_test. The rows must also fit in what
     other rows leave of the voucher's bank leg (VOUCHER_BANK_LEG_CONSUMED, voucher_bank_leg.py), and every linked row
     records reconciliation_method 'manual' so it can be unlinked);
  2. template_id + mode + entry_description: expand a booking template per row (one_line_per_tx) or on the sum
     (sum_per_account);
  3. manual_lines + entry_description: caller-built balanced lines.

A row a booking review rule matches (accounted#130 step 2) is refused for a new samlingsverifikat
(BOOKING_REVIEW_BULK_REFUSED): a person books it on its own from its review.

Rows of several dates may only be linked to an existing verifikat: one document, such as Stripe's monthly fee invoice, is
settled by bank rows of many days. A new samlingsverifikat needs one date.

Rules before the RPC: every row belongs to the company; one currency, and that currency SEK; the booking-time
duplicate guard per row unless force=true (then each dismissed candidate is recorded in behandlingshistorik); the lines
of a new verifikat only on active accounts of the company's chart; a template the caller can see; the dimension policy;
importmoms with its base. The RPC re-checks tenant scope, date, direction, balance, bank net, periods and
not-already-booked, all inside one savepoint.

A dry run runs every rule above, then the RPC's refusals the rows already show (a booked or zero row, two dates, two
directions, a link target that is missing or not posted, manual lines that do not balance or carry an empty line, a bank
net that is not the rows' sum: bank_net_mismatch), and answers the lines the verifikat would carry, with the account
names. It writes nothing. Staging runs the dry run, so an approval never meets a refusal the rows and lines already showed
(crm#1501). A transfer between two of the company's own cash accounts is such a refusal: the bank net counts every 19xx
line, so its other end cancels the row's own; the refusal names the doors that book it.

The RPC wrote journal_entries in SQL; here the samlingsverifikat is drafted and committed through api.bookkeeping.engine
(the only journal writer, PLAN 4.3) after the RPC's own refusals, so a refusal still writes nothing (DECISIONS
banking.api.02).
"""

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.agent import service as agent_service
from api.agent.suggestion_log import record as suggestion_log
from api.bookkeeping import engine, posting_port
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.bank_leg import bank_net_account_test, is_cash_ledger
from api.bookkeeping.booking_review_check import is_person_review, match_booking_of_rows
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.bookkeeping.feed_row_coverage import covered_day_message, covered_feed_rows, is_feed_connector_row
from api.bookkeeping.import_vat_base import refuse_import_vat_without_base
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.sql_posting_business_events import bulk_booked_bank_line_business_event
from api.bookkeeping.template_library import apply_template, library_lines_for_company_skattekonto
from api.bookkeeping.vat_entries import is_generated_vat_account
from api.common.business_event_links import link_business_events_to_draft
from api.common.db import current_db_context
from api.common.error_messages import get_error_message
from api.common.format import format_currency
from api.common.js_error import js_slice
from api.common.link_basis import door_link_basis, resolve_link_basis
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim
from api.dimensions import resolver as dimension_resolver
from api.dimensions import rules as dimension_rules
from api.events.bus import event_bus
from api.events.types import TransactionReconciled, event
from api.invoices.service import OperationOutcome
from api.money import round_ore, to_double
from api.reconciliation import voucher_bank_link
from api.transactions import booking_duplicate, inbox_underlag, is_booked, link_learning
from api.transactions.bank_booking_state import RpcError, capture_bank_booking_context, lock_cash_account_booking_state
from api.transactions.bank_link import is_bank_movement_entry
from api.transactions.voucher_bank_leg import BankLegVerdict, bank_leg_consumed_message

_ZERO = Decimal(0)
_TOLERANCE = Decimal("0.005")
# How far the rows of a link may overrun what other rows leave of the verifikat's bank leg (the RPC's own bound).
_BANK_LEG_OVERRUN = Decimal("0.011")
_CANONICAL_DIM_KEY = re.compile(r"^[1-9][0-9]*\Z")  # Postgres `~ '^[1-9][0-9]*$'`: no trailing-newline match
_PARSE_FLOAT = re.compile(r"^[\t\n\v\f\r    -     　﻿]*([+-]?(?:Infinity|\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?))")


# ── the bulk_book_transactions RPC ─────────────────────────────────────────────────────────────────────────────────


def _refused(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


def _numeric(value: Any) -> Decimal:
  """`COALESCE((line->>'x')::numeric, 0)`: a JSON number or numeric text; anything else is the cast's error."""
  if value is None:
    return _ZERO
  if isinstance(value, bool) or isinstance(value, dict | list):
    raise RpcError(f'invalid input syntax for type numeric: "{value}"', "22P02")
  try:
    return Decimal(str(value).strip())
  except InvalidOperation:
    raise RpcError(f'invalid input syntax for type numeric: "{value}"', "22P02") from None


def _rpc_bag(raw: Any) -> dict[str, str]:
  """The bag the RPC stored: `jsonb_each_text` keys matching ^[1-9][0-9]*$ with btrim'd, non-blank text values."""
  out: dict[str, str] = {}
  for key, value in (raw or {}).items():
    if value is None:
      continue
    as_text = ("true" if value else "false") if isinstance(value, bool) else value if isinstance(value, str) else str(value)
    trimmed = as_text.strip(" ")
    if _CANONICAL_DIM_KEY.match(key) and trimmed != "":
      out[key] = trimmed
  return out


def _jsonb_text(value: Any) -> str | None:
  """`line->>'line_description'`."""
  if value is None:
    return None
  return value if isinstance(value, str) else str(value)


def _bank_totals(bank_context: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
  """The rows' sum per settlement ledger."""
  totals: dict[str, Decimal] = {}
  for entry in bank_context:
    totals[entry["settlement_account"]] = totals.get(entry["settlement_account"], _ZERO) + Decimal(str(entry["amount"]))
  return totals


async def _settlement_unchanged(bank_context: Sequence[Mapping[str, Any]], booked: Mapping[str, Decimal]) -> None:
  """The RPC's post-write check: per settlement ledger, the context's bank total must equal the verifikat's net on
  that ledger, else BANK_BOOKING_SETTLEMENT_CHANGED (PT409, the whole call rolls back)."""
  for ledger, amount in _bank_totals(bank_context).items():
    if abs(amount - booked.get(ledger, _ZERO)) > _TOLERANCE:
      raise RpcError("BANK_BOOKING_SETTLEMENT_CHANGED", "PT409")


async def _consumed_bank_leg(
  session: AsyncSession, company: str, journal_entry_id: str, ids: Sequence[str], currency: str, totals: Mapping[str, Decimal]
) -> dict[str, Any] | None:
  """The first settlement ledger whose bank leg the rows do not fit in (#3507): per ledger and in the rows' direction,
  what the verifikat books less what other bank rows already hold of it (a pointer holds the whole row, a bank_line slice
  its allocated amount). Nothing held or nothing booked in the direction passes here: the bank net check and the
  bank-anchor guard decide those. The verifikat's row lock serialises two links to it."""
  for ledger in sorted(totals):
    amount = totals[ledger]
    if amount == 0:
      continue
    leg = (
      await session.execute(
        text("""
          WITH own AS (SELECT id FROM cash_accounts WHERE company_id = :c AND ledger_account = :ledger)
          SELECT
            COALESCE((
              SELECT SUM(CASE WHEN :sign > 0 THEN GREATEST(l.debit_amount - l.credit_amount, 0) ELSE LEAST(l.debit_amount - l.credit_amount, 0) END)
              FROM journal_entry_lines l WHERE l.journal_entry_id = CAST(:je AS uuid) AND l.account_number = :ledger
            ), 0) AS booked,
            COALESCE((
              SELECT SUM(h.amount) FROM (
                SELECT t.amount, t.cash_account_id FROM transactions t
                WHERE t.company_id = :c AND t.journal_entry_id = CAST(:je AS uuid) AND NOT (t.id = ANY(CAST(:ids AS uuid[])))
                  AND COALESCE(t.currency, 'SEK') = :currency
                UNION ALL
                SELECT x.allocated_amount, t.cash_account_id FROM transaction_voucher_links x JOIN transactions t ON t.id = x.transaction_id
                WHERE x.company_id = :c AND x.journal_entry_id = CAST(:je AS uuid) AND x.role = 'bank_line'
                  AND NOT (x.transaction_id = ANY(CAST(:ids AS uuid[])))
                  AND t.journal_entry_id IS DISTINCT FROM CAST(:je AS uuid) AND COALESCE(t.currency, 'SEK') = :currency
              ) h
              WHERE sign(h.amount) = :sign AND (h.cash_account_id IS NULL OR h.cash_account_id = (SELECT id FROM own))
            ), 0) AS held
        """),
        {"c": company, "je": journal_entry_id, "ledger": ledger, "ids": list(ids), "currency": currency, "sign": 1 if amount > 0 else -1},
      )
    ).one()
    if abs(leg.held) < _TOLERANCE or abs(leg.booked) < _TOLERANCE:
      continue
    remaining = leg.booked - leg.held
    if amount > remaining + _BANK_LEG_OVERRUN if amount > 0 else amount < remaining - _BANK_LEG_OVERRUN:
      return {"account": ledger, "tx_sum": amount, "booked": leg.booked, "held": leg.held, "remaining": remaining}
  return None


async def _door_basis(session: AsyncSession, door: str) -> str | None:
  """resolve_link_basis(door, p_actor_type): the commit actor, else the session's actor setting. A system session with no
  user only marks the service door, which carried no actor setting in Accounted (as match_batch_allocate reads it)."""
  actor = get_actor()
  ctx = current_db_context(session)
  if actor is None and ctx is not None and ctx.user_id is None and ctx.actor_type == "system":
    return door_link_basis(door, None)
  return await resolve_link_basis(session, door, actor.type if actor is not None else None)


async def bulk_book_transactions_rpc(
  session: AsyncSession,
  tx_ids: Sequence[Any],
  existing_journal_entry_id: Any | None,
  new_entry: Any | None,
  company_id: Any,
  user_id: Any | None = None,
  commit_method: str | None = None,
  *,
  event_ids: Sequence[Any] | None = None,
  event_mode: str | None = None,
) -> dict[str, Any]:
  """`bulk_book_transactions(p_tx_ids, p_existing_journal_entry_id, p_new_entry, p_company_id, p_user_id,
  p_commit_method, p_event_ids, p_event_mode)`; the actor (p_actor_type, p_actor_label) is the commit actor of the scope
  (run_with_actor). `commit_method` is stored on a new verifikat as given; `event_ids`, the posting port's
  bank.categorized events, one per bank line, are linked to it before its number is drawn. Returns the RPC's jsonb answer
  `{ok, code?, details?, mode?, journal_entry_id?, voucher_series?, voucher_number?, linked_tx_count?, tx_sum?,
  docs_linked?}`. A RAISE (or any database or engine error) rolls the whole call back and raises."""
  async with session.begin_nested():
    return await _bulk_book(session, list(tx_ids), existing_journal_entry_id, new_entry, str(company_id), user_id, commit_method, event_ids, event_mode)


async def _bulk_book(
  session: AsyncSession,
  tx_ids: list[Any],
  existing_je: Any | None,
  new_entry: Any | None,
  company: str,
  user_id: Any | None,
  commit_method: str | None,
  event_ids: Sequence[Any] | None,
  event_mode: str | None,
) -> dict[str, Any]:
  # The acting user. The SQL honoured p_user_id only for a service_role caller, as COALESCE(p_user_id, auth.uid()),
  # and pinned every other caller to its own auth.uid(). Fortknox has no service-role client: a signed-in session
  # (a user actor) is the authenticated caller and is pinned to its own user; any other door (api key, MCP, agent,
  # cron, system, no context) is the service door, where the asserted user_id wins (DECISIONS banking.api.02).
  db_ctx = current_db_context(session)
  session_user = db_ctx.user_id if db_ctx is not None else None
  if session_user is not None and db_ctx is not None and db_ctx.actor_type in (None, "user"):
    caller: Any = session_user
  else:
    caller = user_id if user_id is not None else session_user
  if caller is None:
    return _refused("BULK_BOOK_UNAUTHORIZED")
  member = (await session.execute(text("SELECT 1 FROM company_members WHERE user_id = :u AND company_id = :c"), {"u": str(caller), "c": company})).first()
  if member is None:
    return _refused("BULK_BOOK_UNAUTHORIZED")

  if not tx_ids:
    return _refused("BULK_BOOK_NO_TXS")
  if (existing_je is None and new_entry is None) or (existing_je is not None and new_entry is not None):
    return _refused("BULK_BOOK_INVALID_PAYLOAD")

  await lock_cash_account_booking_state(session, company)
  ids = [str(i) for i in tx_ids]
  rows = [
    pg_row(r)
    for r in (
      await session.execute(
        text("SELECT * FROM transactions WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c ORDER BY id FOR UPDATE"), {"ids": ids, "c": company}
      )
    )
    .mappings()
    .all()
  ]

  tx_date: Any = None
  currency: str | None = None
  currency_seen = False
  direction: str | None = None
  total = _ZERO
  for tx in rows:
    if tx["journal_entry_id"] is not None:
      return _refused("BULK_BOOK_TX_ALREADY_BOOKED", {"tx_id": tx["id"]})
    linked = (await session.execute(text("SELECT 1 FROM transaction_voucher_links WHERE transaction_id = :t"), {"t": tx["id"]})).first()
    if linked is not None:
      return _refused("BULK_BOOK_TX_ALREADY_BOOKED", {"tx_id": tx["id"], "via": "transaction_voucher_links"})
    amount = Decimal(str(tx["amount"]))
    if amount == 0:
      return _refused("BULK_BOOK_TX_ZERO_AMOUNT", {"tx_id": tx["id"]})
    if tx_date is None:
      tx_date = tx["date"]
    # One date only for a new samlingsverifikat; a link may carry rows of several dates (crm#1171).
    elif tx_date != tx["date"] and new_entry is not None:
      return _refused("BULK_BOOK_DATE_MISMATCH", {"first_date": tx_date, "other_date": tx["date"]})
    row_currency = tx["currency"] if tx["currency"] is not None else "SEK"
    if not currency_seen:
      currency, currency_seen = row_currency, True
    elif currency != row_currency:
      return _refused("BULK_BOOK_MIXED_CURRENCY", {"currencies": [currency, row_currency]})
    if direction is None:
      direction = "income" if amount > 0 else "expense"
    elif (direction == "income" and amount < 0) or (direction == "expense" and amount > 0):
      return _refused("BULK_BOOK_DIRECTION_MISMATCH", {"expected": direction, "tx_id": tx["id"]})
    total += amount

  if not rows:
    return _refused("BULK_BOOK_TXS_NOT_FOUND")
  if len(rows) != len(ids):
    return _refused("BULK_BOOK_TXS_NOT_FOUND", {"expected": len(ids), "found": len(rows)})
  # A homogeneous foreign batch is refused too: the debit/credit columns are always kronor and there is no rate.
  if (currency or "SEK") != "SEK":
    return _refused("BULK_BOOK_FOREIGN_CURRENCY", {"currency": currency})

  bank_context = await capture_bank_booking_context(session, company, ids)
  bank_totals = _bank_totals(bank_context)
  # Which lines are the bank side: the rows' settlement ledgers, and all of 19xx when any of them is a 19xx account.
  is_bank_line = bank_net_account_test(list(bank_totals))

  async def insert_links(journal_entry_id: str, basis: str | None) -> None:
    for tx in rows:
      await session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role, link_basis, link_evidence)
          VALUES (:u, :c, :t, :je, :amount, 'bank_line', :basis, NULL)
        """),
        {"u": str(caller), "c": company, "t": tx["id"], "je": journal_entry_id, "amount": Decimal(str(tx["amount"])), "basis": basis},
      )

  async def mark_booked(journal_entry_id: str, basis: str | None, *, source_row: str | None = None, linked: bool = False) -> None:
    """A link records reconciliation_method 'manual' on every row, so koppla bort can undo it; a row put back on the
    verifikat booked from it (`source_row`) restores that booking and records no method (PH 194)."""
    method = ", reconciliation_method = CASE WHEN id = CAST(:source AS uuid) THEN NULL ELSE 'manual' END" if linked else ""
    source = {"source": source_row} if linked else {}
    if len(rows) == 1:
      await session.execute(
        text(f"""
          UPDATE transactions
             SET journal_entry_id = CAST(:je AS uuid){method}, is_business = TRUE, link_basis = :basis, link_evidence = NULL, updated_at = now()
           WHERE id = :id AND company_id = :c
        """),
        {"je": journal_entry_id, "basis": basis, "id": ids[0], "c": company, **source},
      )
    else:
      await session.execute(
        text(f"UPDATE transactions SET is_business = TRUE{method}, updated_at = now() WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c"),
        {"ids": ids, "c": company, **source},
      )

  voucher_series: str | None = "A"
  voucher_number: Any = None
  if existing_je is not None:
    voucher = (
      (
        await session.execute(
          text("""
            SELECT id, status, voucher_series, voucher_number, source_type, source_id FROM journal_entries
            WHERE id = CAST(:id AS uuid) AND company_id = :c FOR UPDATE
          """),
          {"id": str(existing_je), "c": company},
        )
      )
      .mappings()
      .first()
    )
    if voucher is None:
      return _refused("BULK_BOOK_JE_NOT_FOUND", {"journal_entry_id": str(existing_je)})
    if voucher["status"] != "posted":
      return _refused("BULK_BOOK_JE_NOT_POSTED", {"status": voucher["status"]})
    lines = (
      await session.execute(
        text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je"), {"je": str(existing_je)}
      )
    ).all()
    voucher_bank_net = sum((Decimal(r.debit_amount) - Decimal(r.credit_amount) for r in lines if is_bank_line(r.account_number)), _ZERO)
    if abs(voucher_bank_net - total) > _TOLERANCE:
      return _refused("BULK_BOOK_AMOUNT_MISMATCH", {"tx_sum": total, "voucher_bank_net": voucher_bank_net})

    leg = await _consumed_bank_leg(session, company, str(existing_je), ids, currency or "SEK", bank_totals)
    if leg is not None:
      return _refused(
        "VOUCHER_BANK_LEG_CONSUMED",
        {"journal_entry_id": str(existing_je), "voucher_series": voucher["voucher_series"], "voucher_number": voucher["voucher_number"], **leg},
      )

    basis = await _door_basis(session, "user_confirmed")
    await insert_links(str(existing_je), basis)
    booked: dict[str, Decimal] = {}
    for r in lines:
      booked[r.account_number] = booked.get(r.account_number, _ZERO) + Decimal(r.debit_amount) - Decimal(r.credit_amount)
    await _settlement_unchanged(bank_context, booked)
    source_row = str(voucher["source_id"]) if voucher["source_type"] == "bank_transaction" and voucher["source_id"] else None
    await mark_booked(str(existing_je), basis, source_row=source_row, linked=True)
    target_je = str(existing_je)
    voucher_series = voucher["voucher_series"]
    voucher_number = voucher["voucher_number"]
  else:
    entry = new_entry if isinstance(new_entry, Mapping) else {}
    description = entry.get("description")
    if description is None or (description if isinstance(description, str) else str(description)).strip() == "":
      return _refused("BULK_BOOK_MISSING_DESCRIPTION")
    entry_lines = entry.get("lines")
    if not isinstance(entry_lines, list) or len(entry_lines) < 2:
      return _refused("BULK_BOOK_NO_LINES")

    submitted = sorted({str(line["account_number"]) for line in entry_lines if isinstance(line, Mapping) and line.get("account_number") is not None})
    active = {
      r[0]
      for r in (
        await session.execute(
          text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND is_active = true AND account_number = ANY(:n)"),
          {"c": company, "n": submitted},
        )
      ).all()
    }
    invalid = [n for n in submitted if n not in active]
    if invalid:
      return _refused("BULK_BOOK_INVALID_ACCOUNT", {"invalid_accounts": invalid})

    total_debit = total_credit = bank_net = _ZERO
    for line in entry_lines:
      account = line.get("account_number")
      debit, credit = _numeric(line.get("debit_amount")), _numeric(line.get("credit_amount"))
      if debit < 0 or credit < 0:
        return _refused("BULK_BOOK_NEGATIVE_LINE", {"account": account})
      if debit > 0 and credit > 0:
        return _refused("BULK_BOOK_BOTH_SIDES_NONZERO", {"account": account})
      if "dimensions" in line and not isinstance(line["dimensions"], Mapping):
        return _refused("BULK_BOOK_INVALID_DIMENSIONS", {"account": account})
      total_debit += debit
      total_credit += credit
      if account is not None and is_bank_line(account):
        bank_net += debit - credit
    if abs(total_debit - total_credit) > _TOLERANCE:
      return _refused("BULK_BOOK_UNBALANCED", {"debit_sum": total_debit, "credit_sum": total_credit})
    if abs(bank_net - total) > _TOLERANCE:
      return _refused("BULK_BOOK_AMOUNT_MISMATCH", {"tx_sum": total, "lines_bank_net": bank_net})

    period = (
      (
        await session.execute(
          text("""
            SELECT id, is_closed, locked_at FROM fiscal_periods
            WHERE company_id = :c AND CAST(CAST(:d AS text) AS date) BETWEEN period_start AND period_end ORDER BY period_start DESC LIMIT 1
          """),
          {"c": company, "d": tx_date},
        )
      )
      .mappings()
      .first()
    )
    if period is None:
      return _refused("BULK_BOOK_NO_FISCAL_PERIOD", {"tx_date": tx_date})
    if period["is_closed"] or period["locked_at"] is not None:
      return _refused("BULK_BOOK_PERIOD_LOCKED", {"fiscal_period_id": str(period["id"])})

    # The lines as the RPC inserted them (sort_order order; bag normalized), then the settlement check the RPC ran
    # after its insert, before anything is written here.
    prepared: list[tuple[int, int, dict[str, Any]]] = []
    for index, line in enumerate(entry_lines):
      sort_order = int(_numeric(line["sort_order"])) if line.get("sort_order") is not None else index
      prepared.append(
        (
          sort_order,
          index,
          {
            "account_number": line.get("account_number"),
            "debit_amount": _numeric(line.get("debit_amount")),
            "credit_amount": _numeric(line.get("credit_amount")),
            "currency": _jsonb_text(line.get("currency")) or "SEK",
            "line_description": _jsonb_text(line.get("line_description")),
            "dimensions": _rpc_bag(line.get("dimensions")),
          },
        )
      )
    lines_in_order = [p[2] for p in sorted(prepared, key=lambda p: (p[0], p[1]))]
    booked = {}
    for line in lines_in_order:
      booked[line["account_number"]] = booked.get(line["account_number"], _ZERO) + line["debit_amount"] - line["credit_amount"]
    await _settlement_unchanged(bank_context, booked)

    draft = await engine.create_draft_entry(
      session,
      company,
      caller,
      {
        "fiscal_period_id": str(period["id"]),
        "entry_date": tx_date,
        "description": description if isinstance(description, str) else str(description),
        "source_type": "manual",
        "voucher_series": voucher_series,
        "bank_booking_context": bank_context,
        "lines": lines_in_order,
      },
      # The RPC never ran the registry validation: every door ran the dimension policy before calling it.
      replay_dimensions=True,
    )
    # The posting port's events, linked to the draft before its number is drawn.
    await link_business_events_to_draft(session, company, draft["id"], event_ids, "produced", event_mode)
    committed = await engine.commit_entry(session, company, caller, draft["id"], commit_method, function_commit=True)
    voucher_number = committed["voucher_number"]
    basis = await _door_basis(session, "user_created")
    await insert_links(draft["id"], basis)
    await mark_booked(draft["id"], basis)
    target_je = draft["id"]

  docs_linked = len(
    (
      await session.execute(
        text("""
          UPDATE document_attachments AS d
             SET journal_entry_id = CAST(:je AS uuid), link_basis = :basis, link_evidence = jsonb_build_object('rule_id', 'bank_row_document_pin'),
                 updated_at = now()
          FROM transactions AS t
          WHERE t.id = ANY(CAST(:ids AS uuid[])) AND t.company_id = :c AND t.document_id = d.id AND d.company_id = :c AND d.journal_entry_id IS NULL
          RETURNING d.id
        """),
        {"je": target_je, "ids": ids, "c": company, "basis": await _door_basis(session, "system_derived")},
      )
    ).all()
  )

  return {
    "ok": True,
    "mode": "link_existing" if existing_je is not None else "create_new",
    "journal_entry_id": target_je,
    "voucher_series": voucher_series,
    "voucher_number": voucher_number,
    "linked_tx_count": len(rows),
    "tx_sum": total,
    "docs_linked": docs_linked,
  }


# ── bulk-book.ts ───────────────────────────────────────────────────────────────────────────────────────────────────


def _parse_float(value: Any) -> float:
  """`parseFloat(value || '0') || 0` over a form-line amount string."""
  raw = value if value else "0"
  m = _PARSE_FLOAT.match(str(raw))
  if not m:
    return 0.0
  number = m.group(1)
  parsed = float(number.replace("Infinity", "inf"))
  return parsed or 0.0


def _failure(code: str, details: Any = None, error: BaseException | None = None, message_sv: str | None = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details=details, error=error, message_sv=message_sv)


def _with_optional(line: dict[str, Any], **optional: Any) -> dict[str, Any]:
  """Keys the TS left `undefined` are left out (JSON omits them; the RPC tests `line ? 'dimensions'`)."""
  for key, value in optional.items():
    if value is not None:
      line[key] = value
  return line


def _tx_sum(txs: Sequence[Mapping[str, Any]], magnitude: bool) -> Decimal:
  """`roundOre(txs.reduce((s, t) => s + t.amount, 0))` (or of Math.abs(t.amount)): summed in doubles, row order."""
  total = 0.0
  for tx in txs:
    amount = to_double(tx["amount"])
    total += abs(amount) if magnitude else amount
  return round_ore(total)


def manual_business_line_test(ledgers: Sequence[str]) -> Callable[[str], bool]:
  """manualBusinessLineTest: which manual lines the header default_dimensions tag: every line except the bank side
  (bank_net_account_test over the rows' settlement ledgers) and the moms lines, as categorize books them. A project or
  cost centre belongs to the cost or revenue, never to the settlement or the moms on it (crm#1313)."""
  is_bank_side = bank_net_account_test(ledgers)
  return lambda account: not is_bank_side(account) and not is_generated_vat_account(account)


def manual_entry_lines(manual_lines: Sequence[Mapping[str, Any]], default_dimensions: Any, is_business_line: Callable[[str], bool]) -> list[dict[str, Any]]:
  """The manual_lines path's samlingsverifikat lines: amounts through roundOre, sort_order by position, and the per-line
  bag merged over the header default (the line wins), which tags the business lines only."""
  return [
    _with_optional(
      {
        "account_number": line["account_number"],
        "debit_amount": round_ore(line["debit_amount"]),
        "credit_amount": round_ore(line["credit_amount"]),
        "currency": line["currency"],
      },
      line_description=line.get("line_description"),
      sort_order=i,
      dimensions=dimension_resolver.merge_dimension_bags(default_dimensions if is_business_line(line["account_number"]) else None, line.get("dimensions")),
    )
    for i, line in enumerate(manual_lines)
  ]


def template_entry_lines(
  mode: str, template_lines: Sequence[Mapping[str, Any]], txs: Sequence[Mapping[str, Any]], currency: str, default_dimensions: Any
) -> list[dict[str, Any]]:
  """The template path's lines. sum_per_account: one application at roundOre of the summed |amount|, one line per
  template line. one_line_per_tx: the template per row at |amount|, each line tagged '<label>: <first 40 chars of the
  row's description>' (BFL 5 kap 7 §). Each line's amounts through parseFloat(...) || 0, all-zero lines dropped, then
  roundOre. The header default tags the template's business lines only (crm#1313); a tag the template sets on a business
  line wins over it, per key."""
  lines: list[dict[str, Any]] = []

  def applied(amount: Any) -> list[tuple[Mapping[str, Any], dict[str, Any]]]:
    # apply_template answers one form line per template line, in order.
    return list(zip(template_lines, apply_template(template_lines, amount), strict=True))

  def push(template_line: Mapping[str, Any], form_line: Mapping[str, Any], line_description: Any) -> None:
    debit, credit = _parse_float(form_line["debit_amount"]), _parse_float(form_line["credit_amount"])
    if debit == 0 and credit == 0:
      return
    lines.append(
      _with_optional(
        {"account_number": form_line["account_number"], "debit_amount": round_ore(debit), "credit_amount": round_ore(credit), "currency": currency},
        line_description=line_description,
        sort_order=len(lines),
        dimensions=dimension_resolver.merge_dimension_bags(
          default_dimensions if template_line.get("type") == "business" else None, form_line.get("dimensions")
        ),
      )
    )

  if mode == "sum_per_account":
    # Per-row detail stays recoverable via transaction_voucher_links.
    for template_line, form_line in applied(_tx_sum(txs, magnitude=True)):
      push(template_line, form_line, form_line.get("line_description") or None)
  else:
    for tx in txs:
      for template_line, form_line in applied(abs(to_double(tx["amount"]))):
        tx_tag = js_trim(js_slice(tx.get("description") or "", 40))
        label = form_line.get("line_description")
        push(template_line, form_line, js_trim(f"{label if label is not None else ''}: {tx_tag}") if tx_tag else (label or None))
  return lines


def dry_run_preview(
  tx_ids: Sequence[str],
  txs: Sequence[Mapping[str, Any]],
  currency: str,
  existing_je: str | None,
  existing_entry_date: str | None,
  new_entry: Mapping[str, Any] | None,
  force: Any,
) -> dict[str, Any]:
  """A dry run's preview: the rows' date (the earliest and the latest when a link spans several), direction and first
  counterparty text, their signed SEK sum (roundOre, summed in doubles) and its magnitude, the lines the verifikat would
  carry, and what the RPC still re-checks."""
  tx_sum = _tx_sum(txs, magnitude=False)
  first = next((t for t in txs if str(t["id"]) == tx_ids[0]), txs[0])
  dates = sorted({t["date"] for t in txs})
  preview: dict[str, Any] = {
    "mode": "link_existing" if existing_je else "create_new",
    "tx_count": len(txs),
    "tx_date": dates[0] if len(dates) > 1 else first["date"],
  }
  if len(dates) > 1:
    preview["tx_date_to"] = dates[-1]
  preview |= {
    "direction": "income" if first["amount"] > 0 else "expense",
    # The first row's counterparty text, for a title the approver recognises.
    "lead_description": js_slice(js_trim(first.get("merchant_name") or first.get("description") or ""), 40),
    # Signed SEK sum of the selected rows (this path is SEK-only).
    "tx_sum": tx_sum,
    "tx_sum_abs": abs(tx_sum),
    "currency": currency,
  }
  if existing_je:
    preview["existing_journal_entry_id"] = existing_je
    preview["existing_entry_date"] = existing_entry_date
  if new_entry is not None:
    preview["entry_description"] = new_entry["description"]
    preview["lines"] = new_entry["lines"]
  if force:
    preview["duplicate_guard"] = "bypassed (force=true)"
  preview["note"] = "The RPC re-checks date, direction, balance, period locks and not-already-booked at commit."
  return preview


def _has_voucher_links(tx: Mapping[str, Any]) -> bool:
  return bool(tx.get("transaction_voucher_links"))


def row_shape_refusal(tx_ids: Sequence[str], txs: Sequence[Mapping[str, Any]], *, link_existing: bool) -> OperationOutcome | None:
  """The first refusal the RPC would give that the selected rows already show: a row with a verifikat, a zero row, two
  dates or two directions (BFL 5 kap 6 § allows one gemensam verifikation only for likartade affärshändelser of one day).
  Two dates are refused only for a new samlingsverifikat: a link to an existing verifikat records which rows settle it,
  and one document can be settled by rows of several days. Checked in the caller's order, like the RPC's first offender."""
  by_id = {str(t["id"]): t for t in txs}
  ordered = [by_id[i] for i in tx_ids if i in by_id]
  if not ordered:
    return None
  for tx in ordered:
    if tx.get("journal_entry_id"):
      return _failure("BULK_BOOK_TX_ALREADY_BOOKED", {"tx_id": tx["id"]})
  # The RPC refuses a voucher link of any role, on a row with no pointer.
  for tx in ordered:
    if _has_voucher_links(tx):
      return _failure("BULK_BOOK_TX_ALREADY_BOOKED", {"tx_id": tx["id"], "via": "transaction_voucher_links"})
  for tx in ordered:
    if tx["amount"] == 0:
      return _failure("BULK_BOOK_TX_ZERO_AMOUNT", {"tx_id": tx["id"]})
  first_date = ordered[0]["date"]
  other_date = None if link_existing else next((t for t in ordered if t["date"] != first_date), None)
  if other_date is not None:
    return _failure("BULK_BOOK_DATE_MISMATCH", {"first_date": first_date, "other_date": other_date["date"]})
  income = ordered[0]["amount"] > 0
  other = next((t for t in ordered if (t["amount"] < 0 if income else t["amount"] > 0)), None)
  if other is not None:
    return _failure("BULK_BOOK_DIRECTION_MISMATCH", {"expected": "income" if income else "expense", "tx_id": other["id"]})
  return None


def manual_lines_refusal(lines: Sequence[Mapping[str, Any]]) -> OperationOutcome | None:
  """Manual lines that the RPC would refuse or that are no bokföringspost: a line with neither a debit nor a credit (BFL 5
  kap 6 §), or debits and credits that do not balance, each line rounded as it is stored."""
  empty = next((i for i, line in enumerate(lines) if round_ore(line["debit_amount"]) == 0 and round_ore(line["credit_amount"]) == 0), None)
  if empty is not None:
    return _failure(
      "VALIDATION_ERROR",
      {"issues": [{"field": f"manual_lines.{empty}", "message": "debit_amount och credit_amount kan inte båda vara noll."}]},
      message_sv=f"manual_lines.{empty}: en verifikationsrad måste ha ett belopp i debet eller kredit (BFL 5 kap 6 §).",
    )
  balance = line_balance(lines)
  if not balance.balanced:
    return _failure(
      "BULK_BOOK_UNBALANCED",
      {"total_debit": balance.total_debit, "total_credit": balance.total_credit},
      message_sv=f"Verifikationen balanserar inte ({format_currency(balance.total_debit)} debet vs {format_currency(balance.total_credit)} kredit).",
    )
  return None


async def _settlement_ledgers_by_row(session: AsyncSession, company_id: Any, txs: Sequence[Mapping[str, Any]], log: Any) -> dict[str, str]:
  """The ledger each selected row settles on, by row id: its cash account's ledger, or for a row without one the
  company's only enabled account in its currency, else 1930 (the answer capture_bank_booking_context gives the RPC). One
  read per cash account. Raises on a failed cash account lookup (nothing is written yet)."""
  by_cash_account: dict[Any, str] = {}
  for tx in txs:
    cash_account_id = tx.get("cash_account_id")
    if cash_account_id not in by_cash_account:
      by_cash_account[cash_account_id] = await resolve_settlement_account(session, company_id, cash_account_id, log)
  return {tx["id"]: by_cash_account[tx.get("cash_account_id")] for tx in txs}


class BankNetMismatch(TypedDict):
  """A bank net the RPC refuses: the rows' sum against what the lines move on their ledgers."""

  tx_sum: Decimal
  lines_bank_net: Decimal
  # The first ledger, in account order, that does not move by its own rows' sum.
  account: NotRequired[str]
  account_tx_sum: NotRequired[Decimal]
  account_net: NotRequired[Decimal]
  # A transfer between own cash accounts: every row's own ledger moves by its rows' sum, and these other 19xx accounts
  # move too. The RPC counts them into the bank net (the whole 1900-1999 range), so it refuses.
  transfer_accounts: NotRequired[list[str]]


def bank_net_mismatch(rows: Sequence[Mapping[str, Any]], lines: Sequence[Mapping[str, Any]]) -> BankNetMismatch | None:
  """bankNetMismatch: the bank net bulk_book_transactions measures before it posts a new verifikat or links rows ({ledger,
  amount}) to a posted one: the lines on the rows' ledgers (bank_net_account_test) must move by the rows' signed sum
  (BULK_BOOK_AMOUNT_MISMATCH), and each ledger by its own rows' sum (BANK_BOOKING_SETTLEMENT_CHANGED). The dry run, which
  staging runs, asks this so nothing reaches an approval that the RPC refuses at commit (crm#1501). None when the lines
  pass."""

  def net(test: Any) -> Decimal:
    total = 0.0
    for line in lines:
      if test(str(line["account_number"])):
        total = total + to_double(line["debit_amount"]) - to_double(line["credit_amount"])
    return round_ore(total)

  def off(a: Decimal, b: Decimal) -> bool:
    return abs(to_double(a) - to_double(b)) > 0.005

  tx_sum = _tx_sum(rows, magnitude=False)
  lines_bank_net = net(bank_net_account_test([r["ledger"] for r in rows]))
  base: BankNetMismatch = {"tx_sum": tx_sum, "lines_bank_net": lines_bank_net}
  ledgers = sorted({r["ledger"] for r in rows})
  for ledger in ledgers:
    ledger_sum = _tx_sum([r for r in rows if r["ledger"] == ledger], magnitude=False)
    ledger_net = net(lambda account, own=ledger: account == own)
    if off(ledger_net, ledger_sum):
      return {**base, "account": ledger, "account_tx_sum": ledger_sum, "account_net": ledger_net}
  if not off(lines_bank_net, tx_sum):
    return None
  # Each ledger moves by its own rows: what is left is another of the company's cash accounts, the other end of a transfer.
  transfer = sorted({a for a in (str(line["account_number"]) for line in lines) if is_cash_ledger(a) and a not in ledgers})
  return {**base, "transfer_accounts": transfer} if transfer else base


def bank_net_refusal(mismatch: BankNetMismatch, ledgers: Sequence[str], link_existing: bool) -> OperationOutcome:
  """The Swedish refusal for a bank net mismatch: naming the account and both amounts, or for a transfer between own cash
  accounts the two doors that book it (crm#1501: categorize the row with the other account as motkonto, then link the
  other account's row to that verifikat)."""
  bank_accounts = sorted(set(ledgers))
  details: dict[str, Any] = {**mismatch, "bank_accounts": bank_accounts}
  if link_existing:
    details["link_existing"] = True
  if mismatch.get("transfer_accounts"):
    own, other = ", ".join(bank_accounts), ", ".join(mismatch["transfer_accounts"])
    if link_existing:
      message = f"Verifikationen är en överföring mellan egna konton ({own} och {other}), som samlingskopplingen inte tar. "
      message += "Koppla raden till verifikationen en och en (link_transaction_to_journal_entry)."
    else:
      message = f"En överföring mellan egna konton ({own} och {other}) kan inte bokföras som samlingsverifikation. "
      message += f"Bokför raden på {own} med motkonto {other} (categorize_transaction med account_override {other}) "
      message += f"och koppla sedan raden på {other} till samma verifikation (link_transaction_to_journal_entry)."
    return _failure("BULK_BOOK_AMOUNT_MISMATCH", details, message_sv=message)
  account = mismatch.get("account") or ", ".join(bank_accounts)
  expected, moved = mismatch.get("account_tx_sum", mismatch["tx_sum"]), mismatch.get("account_net", mismatch["lines_bank_net"])
  return _failure(
    "BULK_BOOK_AMOUNT_MISMATCH",
    details,
    message_sv=f"Verifikationen ska röra bankradernas konto {account} med {format_currency(expected)}, men raderna rör det med {format_currency(moved)}.",
  )


async def _chart_check(session: AsyncSession, company_id: Any, accounts: Sequence[str], log: Any) -> OperationOutcome | None:
  """The accounts of a new verifikat's lines (manual or from a template) must be active in the company's chart: the RPC
  refuses any other with BULK_BOOK_INVALID_ACCOUNT at commit, so staging refuses it first, saying which are deactivated
  and which are not in the chart at all. None when every account is active."""
  account_numbers = list(dict.fromkeys(accounts))
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("SELECT account_number, is_active FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"),
        {"c": company_id, "n": account_numbers},
      )
      in_chart = {r.account_number: r.is_active is not False for r in rows}
  except DBAPIError as e:
    log.error("chart_of_accounts lookup failed", error=str(e.orig))  # noqa: TRY400
    return _failure("BULK_BOOK_RPC_FAILED", {"message": get_error_message(e)})
  inactive = [n for n in account_numbers if in_chart.get(n) is False]
  missing = [n for n in account_numbers if n not in in_chart]
  if not inactive and not missing:
    return None
  details: dict[str, Any] = {"invalid_accounts": sorted([*inactive, *missing])}
  if inactive:
    details["inactive_accounts"] = inactive
  if missing:
    details["not_in_chart"] = missing
  return _failure("BULK_BOOK_INVALID_ACCOUNT", details)


async def _with_account_names(session: AsyncSession, company_id: Any, lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """The lines as the approver reads them: each account with its name from the company's chart, else the BAS reference
  name."""
  try:
    async with session.begin_nested():
      rows = await session.execute(
        text("SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"),
        {"c": company_id, "n": list(dict.fromkeys(line["account_number"] for line in lines))},
      )
      names = {r.account_number: r.account_name or "" for r in rows}
  except DBAPIError:
    names = {}

  def name(account: str) -> str | None:
    if account in names:
      return names[account]
    reference = get_bas_reference(account)
    return reference["account_name"] if reference else None

  return [{**line, "account_name": name(line["account_number"])} for line in lines]


async def enforce_bulk_book_dimension_policy(session: AsyncSession, company_id: Any, lines: list[dict[str, Any]], log: Any = None) -> list[dict[str, Any]]:
  """The dimension policy every bulk-book door runs on a new samlingsverifikat's lines before bulk_book_transactions:
  account dimension rules (default/fixed applied; a failed rule fetch fails open), registry validation, then the
  'required' rules on the resulting bags. Raises MandatoryDimensionMissingError / DimensionValidationError."""
  rules = await dimension_rules.fetch_active_dimension_rules(session, company_id)
  if rules is None and log is not None:
    log.warning("dimension rule fetch failed: rules skipped (fail-open)", companyId=str(company_id))
  ruled = dimension_rules.apply_dimension_rules(lines, rules) if rules else lines
  await dimension_resolver.validate_entry_dimensions(session, company_id, ruled)
  if rules:
    dimension_rules.assert_mandatory_dimensions(ruled, rules)
  return ruled


async def run_bulk_book_duplicate_guard(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  txs: Sequence[Mapping[str, Any]],
  *,
  tx_ids: Sequence[str],
  existing_journal_entry_id: str | None,
  force: bool,
  record_dismissal: bool,
  via: str,
  log: Any,
) -> dict[str, Any]:
  """runBulkBookDuplicateGuard: the booking-time duplicate guard every bulk-book door runs before bulk_book_transactions,
  which itself only refuses a row that already has a verifikat. `{ok: True, verdicts}` (by row id, how the guard let it
  through, for its decision's checks; empty on a dry-run force) or `{ok: False, code, details: {candidate,
  transaction_id}}`.

  The OTHER selected rows and the link-existing target are the batch's own, so they never flag. Checked in tx_ids order
  so the flagged row is deterministic; a detection failure never blocks. `force` skips the refusal; with
  `record_dismissal` every dismissed candidate gets a durable behandlingshistorik record (BFNAR 2013:2 kap 8),
  best-effort."""
  tx_by_id = {str(t["id"]): t for t in txs}
  selected = [(tx_id, tx_by_id[tx_id]) for tx_id in tx_ids if tx_id in tx_by_id]
  exclusions = {"excludeTransactionIds": list(tx_ids), "excludeJournalEntryIds": [existing_journal_entry_id] if existing_journal_entry_id else []}

  async def detect_for(tx: Mapping[str, Any]) -> Any:
    return await booking_duplicate.detect_booking_duplicate(session, company_id, booking_duplicate.booking_target(tx), exclusions)

  verdicts: dict[str, dict[str, Any]] = {}
  if not force:
    for tx_id, tx in selected:
      candidate = None
      try:
        candidate = await detect_for(tx)
        verdicts[tx_id] = {"kind": "clear"}
      except Exception as err:
        log.warning("bulk-book duplicate detection failed (continuing)", err=str(err), txId=tx_id)
        verdicts[tx_id] = {"kind": "detection_failed"}
      if candidate:
        return {"ok": False, "code": "TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "details": {"candidate": candidate, "transaction_id": tx_id}}
    return {"ok": True, "verdicts": verdicts}
  if not record_dismissal:
    return {"ok": True, "verdicts": verdicts}
  for tx_id, tx in selected:
    try:
      dismissed = await detect_for(tx)
    except Exception as err:
      log.warning("bulk-book duplicate detection failed under force (continuing)", err=str(err), txId=tx_id)
      verdicts[tx_id] = {"kind": "detection_failed"}
      continue
    if not dismissed:
      verdicts[tx_id] = {"kind": "clear"}
      continue
    verdicts[tx_id] = {"kind": "forced", "journal_entry_id": dismissed["journal_entry_id"], "transaction_id": dismissed["transaction_id"]}
    try:
      log.warning("bulk-book duplicate guard bypassed", reason="force=true", txId=tx_id, dismissedJournalEntryId=dismissed["journal_entry_id"])
      await booking_duplicate.record_duplicate_dismissal(session, company_id, user_id, tx_id, booking_duplicate.dismissal_payload(tx_id, dismissed, via))
    except Exception as err:
      log.error("failed to append duplicate-dismissal behandlingshistorik", error=str(err))  # noqa: TRY400 - logged as the TS log.error did
  return {"ok": True, "verdicts": verdicts}


def _bank_leg_consumed_refusal(details: Mapping[str, Any], row_count: int) -> str:
  """bankLegConsumedRefusal: the Swedish message for the RPC's VOUCHER_BANK_LEG_CONSUMED, in the single doors' wording."""
  number = details["voucher_number"]
  return bank_leg_consumed_message(
    voucher_label=f"{details['voucher_series'] or 'A'}-{number}" if number is not None else str(details["journal_entry_id"]),
    account_number=details["account"],
    amount=round_ore(details["tx_sum"]),
    verdict=BankLegVerdict(False, round_ore(details["booked"]), round_ore(details["held"]), round_ore(details["remaining"])),
    row_count=row_count,
  )


async def _review_blocked_rows(session: AsyncSession, company_id: Any, txs: Sequence[Mapping[str, Any]], lines: Callable[[], Awaitable[Any]]) -> list[str]:
  """The rows whose booking on these lines matches an active booking review rule (accounted#130 step 2)."""
  rules = await load_active_booking_review_rules(session, company_id)
  if not rules:
    return []
  entry_lines = await lines()
  return [tx["id"] for tx in txs if await match_booking_of_rows(session, company_id, [tx], entry_lines, rules)]


async def _template_visible(session: AsyncSession, company_id: Any, user_id: Any, tpl: Mapping[str, Any]) -> bool:
  """btl_select: system templates, the company's own, and the user's teams'."""
  if tpl.get("is_system") is True:
    return True
  if tpl.get("company_id") and str(tpl["company_id"]) == str(company_id):
    return True
  if not tpl.get("team_id"):
    return False
  try:
    async with session.begin_nested():
      member = (
        await session.execute(text("SELECT team_id FROM team_members WHERE team_id = :t AND user_id = :u LIMIT 1"), {"t": tpl["team_id"], "u": user_id})
      ).first()
      if member is not None:
        return True
      owned = (await session.execute(text("SELECT id FROM teams WHERE id = :t AND created_by = :u LIMIT 1"), {"t": tpl["team_id"], "u": user_id})).first()
  except DBAPIError:
    return False
  return owned is not None


async def _link_target(session: AsyncSession, company_id: Any, journal_entry_id: str) -> dict[str, Any] | None:
  """The verifikat the rows would be linked to, with its lines."""
  async with session.begin_nested():
    row = (
      (
        await session.execute(
          text("""
            SELECT id, status, entry_date, source_type FROM journal_entries
            WHERE id = CAST(:id AS uuid) AND company_id = :c
          """),
          {"id": journal_entry_id, "c": company_id},
        )
      )
      .mappings()
      .first()
    )
    if row is None:
      return None
    lines = await session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"), {"id": journal_entry_id}
    )
    return {**pg_row(row), "journal_entry_lines": [dict(line) for line in lines.mappings()]}


async def bulk_book_transactions(
  session: AsyncSession, company_id: Any, user_id: Any, log: Any, body: Mapping[str, Any], *, dry_run: bool = False, via: str | None = None
) -> OperationOutcome:
  """bulkBookTransactions: `ok` with `data` (BulkBookResult) or, on a dry run, `preview`; else a failure code."""
  op_log = log.bind(txCount=len(body["tx_ids"]))
  tx_ids = [str(i) for i in body["tx_ids"]]
  existing_je = str(body["existing_journal_entry_id"]) if body.get("existing_journal_entry_id") else None

  # Manual lines the RPC would refuse, answered from the input alone.
  if dry_run and body.get("manual_lines"):
    line_refusal = manual_lines_refusal(body["manual_lines"])
    if line_refusal is not None:
      return line_refusal

  # The selected rows, once, for every path: the template branch needs the amounts, every branch the currencies.
  try:
    async with session.begin_nested():
      txs = [
        pg_row(r)
        for r in (
          await session.execute(
            text("""
              SELECT t.id, t.amount, t.currency, t.description, t.merchant_name, t.original_description, t.date, t.amount_sek, t.exchange_rate,
                     t.cash_account_id, t.journal_entry_id, t.is_ignored, t.external_id, t.import_source, t.bank_connection_id,
                     t.provider_transaction_id, t.bank_file_import_id,
                     (SELECT coalesce(jsonb_agg(jsonb_build_object('journal_entry_id', l.journal_entry_id)), '[]'::jsonb)
                        FROM transaction_voucher_links l WHERE l.transaction_id = t.id) AS transaction_voucher_links
              FROM transactions t WHERE t.id = ANY(CAST(:ids AS uuid[])) AND t.company_id = :c
            """),
            {"ids": tx_ids, "c": company_id},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError:
    return _failure("BULK_BOOK_TXS_NOT_FOUND")
  if len(txs) != len(tx_ids):
    # Which ids, so the caller can drop or correct them instead of guessing.
    found = {t["id"] for t in txs}
    missing = list(dict.fromkeys(i for i in tx_ids if i.lower() not in found))
    return _failure("BULK_BOOK_TXS_NOT_FOUND", {"expected": len(tx_ids), "found": len(txs), "missing_tx_ids": missing})

  # Currency homogeneity (BFL 4 kap 6 §: one redovisningsvaluta). NULL is the legacy spelling of the default 'SEK'.
  currencies = {t["currency"] if t["currency"] is not None else "SEK" for t in txs}
  if len(currencies) > 1:
    return _failure("BULK_BOOK_MIXED_CURRENCY", {"currencies": sorted(currencies, key=lambda c: c.encode("utf-16-be"))})
  currency = txs[0]["currency"] if txs[0]["currency"] is not None else "SEK"
  if currency != "SEK":
    return _failure("BULK_BOOK_FOREIGN_CURRENCY", {"currency": currency})

  # An ignored row can carry no verifikat: one row fails on the row's CHECK in the RPC, and several were booked through
  # their links, still ignored.
  ignored = next((t for t in txs if t["is_ignored"]), None)
  if ignored is not None:
    return _failure("BANK_ROW_IGNORED", {"tx_id": ignored["id"]})

  # A new samlingsverifikat on a row a posted verifikat already books, though no pointer or link says so (its claim never
  # landed): the gate's answer (is_booked.py). A link to an existing verifikat books nothing new, and a pointer or link is
  # the RPC's own refusal.
  if existing_je is None:
    # In the caller's order, like the RPC's first offender; ids as stored.
    stored = {t["id"]: t for t in txs}
    selected = [stored[i] for i in dict.fromkeys(i.lower() for i in tx_ids) if i in stored]
    unanchored = [t["id"] for t in selected if not t["journal_entry_id"] and not _has_voucher_links(t)]
    named = await is_booked.read_named_bank_rows(session, company_id, unanchored)
    if named == "read_error":
      return _failure("BANK_ROW_READ_FAILED")
    first_named = next((i for i in unanchored if i in named), None)
    if first_named is not None:
      booking = named[first_named]
      return _failure(
        "BULK_BOOK_TX_ALREADY_BOOKED",
        {"tx_id": first_named, "via": "named", "journal_entry_id": booking["journalEntryId"], "voucher": booking["voucher"]},
      )

  # The RPC's own refusals the rows already show, answered on the dry run so a staged booking never waits for an approval
  # that cannot post. The RPC re-checks all of them under its row locks.
  if dry_run:
    row_refusal = row_shape_refusal(tx_ids, txs, link_existing=existing_je is not None)
    if row_refusal is not None:
      return row_refusal

  # Booking-time duplicate guard, parity with /categorize and /book.
  duplicate = await run_bulk_book_duplicate_guard(
    session,
    company_id,
    user_id,
    txs,
    tx_ids=tx_ids,
    existing_journal_entry_id=existing_je,
    force=body.get("force") is True,
    record_dismissal=not dry_run,
    via=via or "bulk_book_force",
    log=op_log,
  )
  if not duplicate["ok"]:
    # Names the verifikat, so the approver and the dialog see which.
    candidate, entry = duplicate["details"]["candidate"], get_error_entry(duplicate["code"])
    message = f"{entry.message_sv if entry else ''} (verifikat {candidate['voucher_label']}, {candidate['entry_date']})".strip()
    return _failure(duplicate["code"], duplicate["details"], message_sv=message)

  # The ledger each row settles on, read once and only when needed.
  ledger_by_row: dict[str, str] | None = None

  async def row_ledgers() -> dict[str, str]:
    nonlocal ledger_by_row
    if ledger_by_row is None:
      ledger_by_row = await _settlement_ledgers_by_row(session, company_id, txs, op_log)
    return ledger_by_row

  new_entry: dict[str, Any] | None = None
  manual_lines = body.get("manual_lines")
  if manual_lines and body.get("entry_description"):
    chart = await _chart_check(session, company_id, [line["account_number"] for line in manual_lines], op_log)
    if chart is not None:
      return chart

    def is_business_line(_account: str) -> bool:
      return False

    if body.get("default_dimensions") is not None:
      try:
        is_business_line = manual_business_line_test(list((await row_ledgers()).values()))
      except Exception as err:
        return _failure("UNKNOWN_ERROR", error=err)
    new_entry = {"description": body["entry_description"], "lines": manual_entry_lines(manual_lines, body.get("default_dimensions"), is_business_line)}
  elif body.get("template_id") and body.get("mode") and body.get("entry_description"):
    try:
      async with session.begin_nested():
        template = (
          (
            await session.execute(
              text("SELECT id, name, lines, is_active, is_system, company_id, team_id FROM booking_template_library WHERE id = CAST(:id AS uuid)"),
              {"id": str(body["template_id"])},
            )
          )
          .mappings()
          .first()
        )
    except DBAPIError:
      template = None
    if not template:
      return _failure("BULK_BOOK_TEMPLATE_NOT_FOUND")
    if not await _template_visible(session, company_id, user_id, template):
      return _failure("BULK_BOOK_TEMPLATE_NOT_FOUND")
    if not template["is_active"]:
      return _failure("BULK_BOOK_TEMPLATE_NOT_FOUND", {"reason": "template_inactive"})

    # A system template's 1630 is the skattekonto: it books the company's skattekonto account, 2012 for an enskild firma
    # that runs it there (PH 175). A company's own template keeps its author's accounts.
    template_lines = template["lines"] or []
    if template["is_system"]:
      template_lines = await library_lines_for_company_skattekonto(session, company_id, template_lines)
    lines = template_entry_lines(body["mode"], template_lines, txs, currency, body.get("default_dimensions"))
    # A template's accounts meet the manual lines' rule, here and not first at approval.
    chart = await _chart_check(session, company_id, [line["account_number"] for line in lines], op_log)
    if chart is not None:
      return chart
    new_entry = {"description": body["entry_description"], "lines": lines}

  # A new samlingsverifikat over feed rows (Stripe) on days the books already hold books that money twice (accounted#101);
  # linking them to the existing verifikat stays open. Bank rows are never read for. One verifikat is all or nothing, so the
  # whole call is refused; the answer names every covered row, the day, what holds it, and the rows a retry may carry
  # (crm#1901).
  if new_entry is not None and any(is_feed_connector_row(t) for t in txs):
    covered = await covered_feed_rows(session, company_id, txs, (await row_ledgers()).get)
    if covered:
      covered_ids = list(dict.fromkeys(i for c in covered for i in c["transaction_ids"]))
      return _failure(
        "BULK_BOOK_LEDGER_DAY_COVERED",
        {
          # The first covered row; coverage lists every one.
          "transaction_id": covered[0]["transaction_ids"][0],
          "covered_through": covered[0]["covered_through"],
          "settlement_account": covered[0]["settlement_account"],
          "transaction_ids": covered_ids,
          "uncovered_transaction_ids": [t["id"] for t in txs if t["id"] not in covered_ids],
          "coverage": covered,
        },
        message_sv=covered_day_message(covered, len(txs))["sv"],
      )

  # Dimension policy: the RPC bypasses the engine's policy, so it runs here.
  if new_entry is not None:
    try:
      new_entry["lines"] = await enforce_bulk_book_dimension_policy(session, company_id, new_entry["lines"], op_log)
    except Exception as err:
      # A BookkeepingError: the doors translate it verbatim.
      if is_bookkeeping_error(err):
        return _failure("UNKNOWN_ERROR", error=err)
      raise

    # Importmoms with no ruta 50 line, as a company's own mall books it when its fiktiv moms sits on 2615 (#83). The RPC
    # does not know momsrutor, so the rule runs here, in the dry run too.
    import_vat = await refuse_import_vat_without_base(session, company_id, new_entry["lines"])
    if import_vat is not None:
      return _failure(import_vat.code, import_vat.details, message_sv=import_vat.message_sv)

    # A row a booking review rule matches is booked on its own, from its review, never in a samlingsverifikat. Refused in
    # the dry run too, so it is never staged.
    async def new_lines() -> Any:
      return new_entry["lines"]

    blocked = await _review_blocked_rows(session, company_id, txs, new_lines)
    if blocked:
      return _failure("BOOKING_REVIEW_BULK_REFUSED", {"transaction_ids": blocked})

  # Linking rows to a posted verifikat books them on its lines: a key, an agent or cron may not book a row a booking
  # review rule matches that way; a person linking in the app has the verifikat in front of them.
  link_actor = get_actor()
  if existing_je and new_entry is None and link_actor is not None and not is_person_review(link_actor):

    async def posted_lines() -> Any:
      try:
        async with session.begin_nested():
          found = await session.execute(
            text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)"), {"id": existing_je}
          )
          return [dict(line) for line in found.mappings()]
      except DBAPIError:
        return []

    blocked = await _review_blocked_rows(session, company_id, txs, posted_lines)
    if blocked:
      return _failure("BOOKING_REVIEW_BULK_REFUSED", {"transaction_ids": blocked})

  if dry_run:
    # The link target: there, posted, and its date (the later of the two dates is the one whose period must be open).
    existing_entry_date: str | None = None
    # The lines whose bank net the RPC measures: the new verifikat's, or the posted one's the rows link to.
    bank_net_lines: Sequence[Mapping[str, Any]] = new_entry["lines"] if new_entry is not None else []
    if existing_je:
      try:
        target = await _link_target(session, company_id, existing_je)
      except DBAPIError as err:
        return _failure("UNKNOWN_ERROR", error=err)
      if target is None:
        return _failure("BULK_BOOK_VOUCHER_NOT_FOUND")
      if target["status"] != "posted":
        return _failure("BULK_BOOK_VOUCHER_NOT_POSTED", {"status": target["status"]})
      # As on the other link doors: the database refuses this write too.
      if not is_bank_movement_entry(target):
        return _failure("LINK_TX_JE_NOT_BANK_MOVEMENT", {"source_type": target["source_type"]})
      existing_entry_date = target["entry_date"]
      bank_net_lines = target["journal_entry_lines"]
    # The RPC's bank net, asked here so staging refuses what the approval could never post (crm#1501).
    try:
      ledgers = await row_ledgers()
    except Exception as err:
      return _failure("UNKNOWN_ERROR", error=err)
    bank_rows = [{"ledger": ledgers[t["id"]], "amount": t["amount"]} for t in txs]
    mismatch = bank_net_mismatch(bank_rows, bank_net_lines)
    if mismatch is not None:
      return bank_net_refusal(mismatch, [r["ledger"] for r in bank_rows], existing_je is not None)
    if new_entry is not None:
      new_entry["lines"] = await _with_account_names(session, company_id, new_entry["lines"])
    preview = dry_run_preview(tx_ids, txs, currency, existing_je, existing_entry_date, new_entry, body.get("force"))
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  # What was on offer for each row, taken before the booking.
  suggestion_snapshot = await suggestion_log.snapshot_suggestions(session, company_id, tx_ids)

  # The posting port's SQL step: a new samlingsverifikat books every row as its own business act, so one bank.categorized
  # event per row, in the order of tx_ids. A link to a posted verifikat posts nothing and records nothing.
  business_events: Any = None
  if new_entry is not None:
    by_id = {t["id"]: t for t in txs}
    template_id = None if manual_lines else body.get("template_id")

    def events() -> list[dict[str, Any]]:
      link_basis = posting_port.link_basis_columns("user_created")
      return [
        bulk_booked_bank_line_business_event(by_id[i], link_basis=link_basis, template_id=str(template_id) if template_id is not None else None) for i in tx_ids
      ]

    try:
      business_events = await posting_port.record_events_for_sql(session, company_id, events=events)
    except Exception as err:
      # strict: an event that could not be recorded stops the booking before any number.
      op_log.error("bulk_book business events not recorded (strict)", error=str(err))
      return _failure("BULK_BOOK_RPC_FAILED", {"message": get_error_message(err)})

  # The engine door, through the posting port.
  given: dict[str, Any] = {"tx_ids": tx_ids, "existing_journal_entry_id": existing_je, "new_entry": new_entry, "commit_method": "bulk_accept"}
  if business_events is not None:
    given["business_events"] = business_events
  try:
    result = await posting_port.commit_sql_posting(session, company_id, user_id, fn="bulk_book_transactions", args=[given])
  except Exception as err:
    op_log.error("bulk_book_transactions RPC error", error=str(err))
    return _failure("BULK_BOOK_RPC_FAILED", {"message": get_error_message(err)})
  if not result or not result.get("ok"):
    code, details = (result or {}).get("code") or "BULK_BOOK_RPC_FAILED", (result or {}).get("details")
    if code == "VOUCHER_BANK_LEG_CONSUMED" and details:
      # Other rows already hold the verifikat's bank leg (GitHub #3507): the single doors' code and message.
      return _failure(code, details, message_sv=_bank_leg_consumed_refusal(details, len(tx_ids)))
    return _failure(code, details)
  journal_entry_id = str(result["journal_entry_id"])

  # One decision row per bank line, all pointing at the one verifikat. Linking to an existing voucher posts no lines of
  # its own. The checks are the guards this door ran, here and inside the RPC; the duplicate verdict is each row's own.
  booked_lines = [
    {"account": line["account_number"], "debit": line["debit_amount"], "credit": line["credit_amount"]} for line in (new_entry["lines"] if new_entry else [])
  ]
  ran_on_new = ("chart", "dimension_policy", "period_lock") if new_entry is not None else ()
  await suggestion_log.record_decisions(
    session,
    suggestion_snapshot,
    [
      {
        "transactionId": tx_id,
        "final": suggestion_log.final_from_lines(journal_entry_id, booked_lines),
        "checks": [
          agent_service.passed("already_booked"),
          agent_service.passed("currency"),
          agent_service.duplicate_check(duplicate["verdicts"].get(tx_id) or {"kind": "clear"}),
          *(agent_service.passed(check) for check in ran_on_new),
        ],
      }
      for tx_id in tx_ids
    ],
    user_id,
  )

  # Complete matched inbox items against the samlingsverifikat. Best-effort.
  for tx_id in tx_ids:
    await inbox_underlag.propagate_underlag_for_booked_transaction(session, company_id, tx_id, journal_entry_id)

  # One transaction.reconciled event per row for existing subscribers. Best-effort.
  try:
    async with session.begin_nested():
      linked = [
        pg_row(r)
        for r in (
          await session.execute(text("SELECT * FROM transactions WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = :c"), {"ids": tx_ids, "c": company_id})
        )
        .mappings()
        .all()
      ]
  except DBAPIError:
    linked = []
  for tx in linked:
    try:
      await event_bus.emit(
        event(TransactionReconciled(transaction=tx, journal_entry_id=journal_entry_id, method="manual", user_id=str(user_id), company_id=str(company_id))),
        session=session,
      )
    except Exception as err:
      op_log.warning("bulk_book transaction.reconciled emission failed", err=str(err), txId=tx["id"], journalEntryId=journal_entry_id)

  # One row linked onto a verifikat the caller named teaches its bank text from it at once (crm#1746). Several rows on one
  # verifikat are a samlingsverifikat, which teaches nothing. Never fails the booking.
  if existing_je and len(tx_ids) == 1:
    await link_learning.learn_from_bank_link(session, company_id, {"transactionId": tx_ids[0], "journalEntryId": journal_entry_id}, "explicit")

  # A new verifikat's line on another bank-fed account (a payout booked against the payment provider's balance) meets that
  # account's open row; it is dated on its rows' one day. Best-effort: a failed ledger read skips the step.
  if new_entry is not None:
    try:
      async with session.begin_nested():
        own_ledgers = list((await row_ledgers()).values())
        voucher = {"journal_entry_id": journal_entry_id, "entry_date": txs[0]["date"], "lines": new_entry["lines"]}
        await voucher_bank_link.link_other_account_rows(session, company_id, user_id, voucher, own_ledgers, op_log)
    except Exception as err:
      op_log.warning("bulk booked, its rows' ledgers unreadable: rows on the other accounts stay open", err=str(err))

  return OperationOutcome(
    ok=True,
    data={
      "mode": result["mode"],
      "journal_entry_id": result["journal_entry_id"],
      "voucher_series": result["voucher_series"],
      "voucher_number": result["voucher_number"],
      "linked_tx_count": result["linked_tx_count"],
      "tx_sum": result["tx_sum"],
      "docs_linked": result["docs_linked"],
    },
  )
