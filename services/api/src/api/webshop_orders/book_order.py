"""The server-side booking flow of one webshop order/refund row (src/lib/webshop-orders/book-order.ts, ported early by
webshops.api.01), shared by the single and the bulk endpoint. Three composable steps, in this order:

1. assert_order_bookable: state guards (already booked/invoiced, unpaid, refund of an invoiced parent, overlap with the
   legacy transactions feed).
2. resolve_order_fx: booking-time retry for a missing SEK conversion on non-SEK rows.
3. book_order_through_engine: chart repair for our own prefill accounts, then the race-free draft -> atomic claim ->
   commit through the posting port (source_type 'webshop_order'), and the orderunderlag archived.

Anything added to the single-order path belongs in these functions, never inline in one route, so single and bulk booking
cannot drift apart. book_webshop_order chains the three for one order by id. `order` is a webshop_orders row
(load_webshop_order's, or a plain `SELECT *`).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping import engine, posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.rows import pg_value
from api.currency import riksbanken
from api.currency.currency_utils import resolve_sek_amount_or_null, sek_of_foreign
from api.logging import Logger
from api.webshop_orders import ensure_accounts, order_bank_row, order_underlag
from api.webshop_orders.booking_lines import default_entry_date
from api.webshop_orders.released_booking import read_released_webshop_bookings

_log: Logger = structlog.get_logger("webshop-orders.book-order")


def webshop_order_row(mapping: Mapping[str, Any]) -> dict[str, Any]:
  """A webshop_orders row as PostgREST's JSON, except that numeric columns stay Decimal: they are booked."""
  return {key: value if isinstance(value, Decimal) else pg_value(value) for key, value in dict(mapping).items()}


def _failure(code: str, **details: Any) -> dict[str, Any]:
  """OrderBookableFailure: a structured-error code plus optional envelope details."""
  return {"code": code, "details": {key: pg_value(value) for key, value in details.items()}} if details else {"code": code}


async def assert_order_bookable(session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any]) -> dict[str, Any] | None:
  """assertOrderBookable: the order's state re-checked server-side (the client list can be stale). None when the row may
  be booked, else the OrderBookableFailure the route answers with."""
  company = str(company_id)
  # An order whose verifikat a plain storno reversed is released and books again; every other verifikat it names books it.
  if order["journal_entry_id"]:
    entry_id = str(order["journal_entry_id"])
    try:
      released = entry_id in await read_released_webshop_bookings(session, company, [entry_id])
    except Exception:
      return _failure("WEBSHOP_ORDER_READ_FAILED")
    if not released:
      return _failure("WEBSHOP_ORDER_ALREADY_BOOKED", journal_entry_id=entry_id)
  if order["invoice_id"]:
    return _failure("WEBSHOP_ORDER_ALREADY_INVOICED", invoice_id=order["invoice_id"])
  # Marked as booked outside the integration: booking it here would post the same business event twice. Voided (the store
  # cancelled the order): the user said nothing is booked. Both marks are user-reversible.
  if order["manually_booked_at"]:
    code = "WEBSHOP_ORDER_VOIDED" if order["manually_voided"] else "WEBSHOP_ORDER_MANUALLY_BOOKED"
    return _failure(code, manually_booked_at=order["manually_booked_at"])
  # Refunds of an invoiced order belong in the credit-note flow. A refund of a voided order would book a return of a sale
  # that was never booked: the store refunded money after the void, so the void is undone and both book together.
  if order["row_type"] == "refund" and order["parent_order_id"]:
    read = await attempt(
      session,
      "SELECT invoice_id, manually_voided FROM webshop_orders WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)",
      {"p": str(order["parent_order_id"]), "c": company},
    )
    # A failed read must not let the refund through as if its parent were open.
    if read.error is not None:
      raise RuntimeError(f"refund parent lookup failed: {db_message(read.error)}")
    parent = read.first
    if parent and parent["invoice_id"]:
      return _failure("WEBSHOP_ORDER_REFUND_PARENT_INVOICED", invoice_id=parent["invoice_id"])
    if parent and parent["manually_voided"]:
      return _failure("WEBSHOP_ORDER_REFUND_PARENT_VOIDED", parent_order_id=order["parent_order_id"])
  if not order["is_paid"] and order["row_type"] == "order":
    return _failure("WEBSHOP_ORDER_NOT_PAID")

  # Double-booking lock against the legacy transactions feed: a booked feed row means this order IS booked via the feed; an
  # open one must be booked or IGNORED there first, and an ignored row unlocks order-side booking, exactly as the error
  # message instructs.
  twin = await read_legacy_transaction(session, company, order)
  if twin and twin["journal_entry_id"]:
    return _failure("WEBSHOP_ORDER_LEGACY_TRANSACTION_BOOKED", transaction_id=twin["id"], journal_entry_id=twin["journal_entry_id"])
  if twin and not twin["is_ignored"]:
    return _failure("WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN", transaction_id=twin["id"])
  return None


async def read_legacy_transaction(session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any]) -> dict[str, Any] | None:
  """The order's row in the legacy transactions feed, None without one. A failed read is no row, as the TS read it."""
  if not order["legacy_transaction_id"]:
    return None
  read = await attempt(
    session,
    "SELECT id, journal_entry_id, is_ignored FROM transactions WHERE id = CAST(:t AS uuid) AND company_id = CAST(:c AS uuid)",
    {"t": str(order["legacy_transaction_id"]), "c": str(company_id)},
  )
  return read.first


async def resolve_order_fx(
  session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any], log: Logger = _log, *, persist: bool = True
) -> dict[str, Any] | None:
  """resolveOrderFx: non-SEK rows book in SEK; the rate is retried once at booking time before refusing (a sync-time
  Riksbanken hiccup should not strand the order). The order with total_sek and exchange_rate resolved, or None when the
  rate still cannot be fetched. `persist=False` (a dry run) resolves the rate without storing it."""
  resolved = dict(order)
  currency = order["currency"].upper()
  if currency == "SEK" or order["total_sek"] is not None:
    return resolved
  try:
    # A refused cache statement must not take the request's transaction with it.
    async with session.begin_nested():
      rate = await riksbanken.fetch_exchange_rate(currency, default_entry_date(order), session)
  except Exception as err:
    log.warning("booking-time FX retry failed", error=repr(err))
    return None
  if not rate or not rate["rate"]:
    return None
  resolved |= {"total_sek": sek_of_foreign(order["total"], rate["rate"]), "exchange_rate": rate["rate"]}
  if persist:
    stored = await attempt(
      session,
      "UPDATE webshop_orders SET total_sek = :total, exchange_rate = :rate WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"total": resolved["total_sek"], "rate": resolved["exchange_rate"], "id": str(order["id"]), "c": str(company_id)},
    )
    if stored.error is not None:
      return None
  return resolved


def webshop_order_business_event(order: Mapping[str, Any], link_basis: LinkBasisColumns) -> dict[str, Any]:
  """webshopOrderBusinessEvent: the business event of a booked order or refund (kind sale.webshop_order, a refund told
  apart by its direction), recorded while POSTING_EVENTS is shadow or strict. Pure. The order row is named by the
  verifikat's source_id; the customer has no party record (the order carries names, never copied here)."""
  currency = order["currency"].upper()
  vat_sek = resolve_sek_amount_or_null(abs(order["total_tax"]), None, currency, order["exchange_rate"])
  evidence = link_basis["link_evidence"]
  return {
    "kind": "sale.webshop_order",
    "category": "income.sales",
    "occurredOn": default_entry_date(order),
    "currency": currency,
    "amount": abs(order["total"]),
    "amountSek": None if order["total_sek"] is None else abs(order["total_sek"]),
    "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": vat_sek}] if vat_sek is not None and vat_sek > 0 else [],
    "evidence": {
      "direction": "out" if order["row_type"] == "refund" else "in",
      "link_basis": link_basis["link_basis"],
      **({"link_evidence": evidence} if evidence is not None else {}),
    },
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": mapping_version("webshopOrder"),
    "jurisdiction": "SE",
  }


@dataclass(frozen=True, slots=True)
class OrderBookingPlacement:
  """Where the order's verifikat may be booked, or why not. `claim_from`: the pointer the claim moves (None for an order
  never booked, the reversed verifikat for a released one). `voucher_series`: the series the verifikat is drafted in, None
  to take the default."""

  failure: dict[str, Any] | None = None
  claim_from: str | None = None
  voucher_series: str | None = None


async def place_order_booking(
  session: AsyncSession, company_id: UUID | str, order: Mapping[str, Any], *, fiscal_period_id: str, voucher_series: str | None = None
) -> OrderBookingPlacement:
  """placeOrderBooking: an order never booked takes the caller's series and period. A released order books again in the
  series and fiscal year of the verifikat its storno reversed, which the storno shares: the new verifikat is numbered after
  the storno, so Radera senaste verifikat can never delete the storno and post the old verifikat again beside the new one.
  A caller asking for another series or year is refused. Raises when the verifikat cannot be read."""
  if not order["journal_entry_id"]:
    return OrderBookingPlacement(voucher_series=voucher_series)
  entry_id = str(order["journal_entry_id"])
  released = (await read_released_webshop_bookings(session, company_id, [entry_id])).get(entry_id)
  if released is None:
    return OrderBookingPlacement(failure=_failure("WEBSHOP_ORDER_ALREADY_BOOKED", journal_entry_id=entry_id))
  if str(fiscal_period_id) != released.fiscal_period_id or (voucher_series is not None and voucher_series != released.voucher_series):
    return OrderBookingPlacement(
      failure=_failure(
        "WEBSHOP_ORDER_REBOOK_OTHER_SERIES_OR_YEAR",
        journal_entry_id=released.id,
        voucher_series=released.voucher_series,
        fiscal_period_id=released.fiscal_period_id,
      )
    )
  return OrderBookingPlacement(claim_from=released.id, voucher_series=released.voucher_series)


async def book_order_through_engine(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, order: Mapping[str, Any], input_: Mapping[str, Any], log: Logger = _log
) -> dict[str, Any]:
  """bookOrderThroughEngine: race-free booking, draft -> atomic claim -> commit. The order row is claimed with a
  conditional update BEFORE anything gets a voucher number: a loser's claim matches zero rows and its draft (no voucher
  yet, so no series gap) is cancelled. A released order is claimed from the reversed verifikat it names, and gets that
  pointer back when the commit fails, so it never names nothing while the reversed verifikat could be posted again. Should
  the storno be deleted between the read and the claim, the freeze trigger refuses the claim.

  `order` has its FX resolved (resolve_order_fx). `input_`: fiscal_period_id, entry_date, description, lines and optionally
  voucher_series and notes. Answers `{ok: True, journal_entry, journal_entry_id, underlag_archived}`, or `{ok: False, kind}`:
  claimed_elsewhere, not_bookable (`failure`), claim_error (`error`) or engine_error (`stage` draft|commit, `error`)."""
  order_id, company = str(order["id"]), str(company_id)
  try:
    placed = await place_order_booking(session, company, order, fiscal_period_id=input_["fiscal_period_id"], voucher_series=input_.get("voucher_series"))
  except Exception as err:
    log.error("webshop order placement read failed", error=repr(err), orderId=order_id)  # noqa: TRY400
    return {"ok": False, "kind": "claim_error", "error": err}
  if placed.failure is not None:
    return {"ok": False, "kind": "not_bookable", "failure": placed.failure}
  claim_from = placed.claim_from

  # The prefill can legitimately reach 3004, 3740 and the 1686 clearing account, none of which the seeded chart has. Only
  # our own closed prefill set is added, and failures here are swallowed so the engine's typed error still wins.
  await ensure_accounts.ensure_webshop_prefill_accounts(session, company, user_id, [line["account_number"] for line in input_["lines"]], log)

  try:
    # The business event is recorded first and linked to the draft, before the claim and before a voucher number is drawn.
    draft = await posting_port.draft_journal_entry(
      session,
      company,
      user_id,
      event=lambda: webshop_order_business_event(order, link_basis_columns("user_created")),
      input_={
        "fiscal_period_id": input_["fiscal_period_id"],
        "entry_date": input_["entry_date"],
        "description": input_["description"],
        "source_type": "webshop_order",
        "source_id": order_id,
        "voucher_series": placed.voucher_series,
        "notes": input_.get("notes"),
        "lines": input_["lines"],
      },
    )
  except Exception as err:
    return {"ok": False, "kind": "engine_error", "stage": "draft", "error": err}
  draft_id = str(draft["id"])

  # The claim guards BOTH links plus the manual mark: a concurrent create-invoice or mark-booked between our read and this
  # update must lose too. A released order is claimed from the verifikat it names: a concurrent booking that moved the
  # pointer first wins.
  claimed = await attempt(
    session,
    """UPDATE webshop_orders SET journal_entry_id = CAST(:draft AS uuid)
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NOT DISTINCT FROM CAST(:claim_from AS uuid)
          AND invoice_id IS NULL AND manually_booked_at IS NULL
        RETURNING id""",
    {"draft": draft_id, "id": order_id, "c": company, "claim_from": claim_from},
  )
  if not claimed.rows:
    await engine.cancel_failed_draft(session, draft_id)
    if claimed.error is not None:
      log.error("webshop order claim failed", error=db_message(claimed.error), orderId=order_id)
      return {"ok": False, "kind": "claim_error", "error": claimed.error}
    # Zero rows matched: someone else booked it between our read and claim.
    return {"ok": False, "kind": "claimed_elsewhere"}

  try:
    entry = await posting_port.commit_journal_entry(session, company, user_id, entry_id=draft_id)
  except Exception as err:
    # Unlinked first, so the row never points at a cancelled draft. A released order gets its reversed verifikat back.
    await attempt(
      session,
      """UPDATE webshop_orders SET journal_entry_id = CAST(:claim_from AS uuid)
          WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:draft AS uuid)""",
      {"draft": draft_id, "id": order_id, "c": company, "claim_from": claim_from},
    )
    await engine.cancel_failed_draft(session, draft_id)
    return {"ok": False, "kind": "engine_error", "stage": "commit", "error": err}

  # The orderunderlag (lines, customer, payment method) on the committed verifikat (#1881). Never fatal: a verifikat left
  # without underlag surfaces on the "saknar underlag" worklist.
  underlag = await order_underlag.archive_webshop_order_underlag(
    session, company_id=company, user_id=user_id, order=order, journal_entry_id=str(entry["id"]), log=log
  )
  return {"ok": True, "journal_entry": entry, "journal_entry_id": str(entry["id"]), "underlag_archived": underlag.ok}


async def load_webshop_order(session: AsyncSession, company_id: UUID | str, order_id: str) -> dict[str, Any] | None:
  """loadWebshopOrder: one order row of the company, or None when it does not exist there (an id that is not a uuid
  included)."""
  read = await attempt(
    session,
    "SELECT * FROM webshop_orders WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": order_id, "c": str(company_id)},
  )
  return webshop_order_row(read.first) if read.first is not None else None


async def book_webshop_order(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  order_id: str,
  input_: Mapping[str, Any],
  log: Logger = _log,
  *,
  transaction_id: str | None = None,
) -> dict[str, Any]:
  """bookWebshopOrder: book one order row by id with the caller's lines, the one write path for a single order whoever
  asks (the dashboard dialog, or an agent through the operation registry); each door only translates the outcome into its
  own envelope. Besides book_order_through_engine's answers: `{ok: False, kind}` not_found, fx_unresolved (`currency`) and
  bank_row_refused (`code`, `details`); a booking also carries `order`.

  `transaction_id` names the bank row that paid the order (crm#1993): checked before anything is posted and linked to the
  posted verifikat after it. A link that fails then leaves the booking standing, answered in `transaction_link`."""
  order = await load_webshop_order(session, company_id, order_id)
  if order is None:
    return {"ok": False, "kind": "not_found"}
  failure = await assert_order_bookable(session, company_id, order)
  if failure is not None:
    return {"ok": False, "kind": "not_bookable", "failure": failure}
  resolved = await resolve_order_fx(session, company_id, order, log)
  if resolved is None:
    return {"ok": False, "kind": "fx_unresolved", "currency": order["currency"]}

  if transaction_id:
    bank_row = await order_bank_row.check_order_bank_row(session, company_id, resolved, input_["lines"], transaction_id, log)
    if not bank_row["ok"]:
      return {"ok": False, "kind": "bank_row_refused", "code": bank_row["code"], "details": bank_row["details"]}

  outcome = await book_order_through_engine(session, company_id, user_id, resolved, input_, log)
  if not outcome["ok"]:
    return outcome
  if not transaction_id:
    return {**outcome, "order": resolved}
  link = await order_bank_row.link_order_bank_row(session, company_id, user_id, transaction_id, outcome["journal_entry_id"], log)
  return {**outcome, "order": resolved, "transaction_link": link}
