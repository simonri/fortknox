"""Book a store's orders and refunds of one day and one payment method as ONE verifikat (port of src/lib/webshop-orders/book-day.ts):
a gemensam verifikation (BFL 5 kap 6 §; BFNAR 2013:2 p. 6.1 counts similar affärshändelser on the same day), with a
dagssammanställning listing every order archived on it as underlag (day_underlag.py).

The lines are the server's, never the caller's: each order's lines come from derive_unattended_order_lines (the same derivation and
refusals as the bulk sweep), and the day's verifikat is their sum, one line per account and side, so sales and refunds stay apart.
An order that cannot be booked unattended (unknown country, missing VAT split, residual) is left out and reported; it stays in Att
bokföra for the single-order dialog.

The day is the order's paid date, else its order date, the same date a single booking uses. Orders without a payment method are not
grouped; book them one by one.

Race-free like the single booking (book_order.py): draft -> conditional claim of every order row -> commit. A row booked elsewhere
between the read and the claim makes the whole day lose (the summed lines include it), every claimed row is released and the draft
is cancelled before it gets a voucher number. Each claimed row freezes like a single booking, and many rows may name the same
verifikat.

An order a storno released (is_webshop_booking_released) books with the day when the day's verifikat lands in the series and fiscal
year of the reversed one (place_order_booking): the day takes the series of its first released order, and one released elsewhere is
left out for the single-order dialog. Its claim moves its pointer from the reversed verifikat, and a lost day gives that pointer
back.
"""

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_validation import find_unresolvable_accounts
from api.accounts.ops import attempt, db_message
from api.bookkeeping import document_service, engine, posting_port
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.service import AccountsNotInChartError, FiscalPeriodNotFoundError, is_bookkeeping_error
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import today_iso_stockholm
from api.common.js_json import js_stringify
from api.common.shared_types import CreateJournalEntryLineInput
from api.common.structured_errors import get_error_entry
from api.logging import Logger
from api.money import round_ore, to_double
from api.public_v1 import service as public_v1
from api.webshop_orders import day_underlag
from api.webshop_orders.book_order import webshop_order_row
from api.webshop_orders.booking_lines import WEBSHOP_PREFILL_ACCOUNTS
from api.webshop_orders.booking_status import is_cancelled_without_refund, where_webshop_order_booked
from api.webshop_orders.day_underlag import order_gross_sek, order_vat_sek
from api.webshop_orders.ensure_accounts import ensure_webshop_prefill_accounts
from api.webshop_orders.released_booking import ReleasedWebshopBooking, read_company_released_webshop_bookings
from api.webshop_orders.unattended_lines import UnattendedLines, derive_unattended_order_lines

_log: Logger = structlog.get_logger("webshop-orders.book-day")

MAX_DAY_ROWS = 500
"""Rows per day booking; prod's largest day and payment method held 20 (2026-10)."""

type Lines = list[CreateJournalEntryLineInput]


def _refused(code: str, *, error: BaseException | None = None, **details: Any) -> dict[str, Any]:
  return {"ok": False, "code": code, **({"details": details} if details else {}), **({"error": error} if error is not None else {})}


def _typed_failure(error: Any) -> dict[str, Any]:
  return _refused(error.code, error=error)


def sum_day_lines(per_order: Sequence[Sequence[Mapping[str, Any]]], description: str) -> Lines:
  """sumDayLines: every order's lines summed per account and side, debits first, each side in account order. Sales and refunds on
  the same account stay two lines, so the verifikat shows both and never nets to an empty line. Balanced whenever every order's
  lines are."""
  debited: defaultdict[str, Decimal] = defaultdict(Decimal)
  credited: defaultdict[str, Decimal] = defaultdict(Decimal)
  for lines in per_order:
    for line in lines:
      account = line["account_number"]
      debited[account] = round_ore(debited[account] + (line["debit_amount"] or 0))
      credited[account] = round_ore(credited[account] + (line["credit_amount"] or 0))
  zero = Decimal(0)
  return [
    {"account_number": account, "debit_amount": amount, "credit_amount": zero, "line_description": description}
    for account, amount in sorted(debited.items())
    if amount > 0
  ] + [
    {"account_number": account, "debit_amount": zero, "credit_amount": amount, "line_description": description}
    for account, amount in sorted(credited.items())
    if amount > 0
  ]


def day_lines_sha256(lines: Sequence[Mapping[str, Any]]) -> str:
  """dayLinesSha256: a fingerprint of the day's verifikat lines. A staged booking pins it, so an order the store changed after the
  review (an amount, a VAT split, the country its rules book on) refuses the approval instead of posting figures nobody saw."""
  canonical = [[line["account_number"], to_double(line["debit_amount"] or 0), to_double(line["credit_amount"] or 0)] for line in lines]
  return hashlib.sha256(js_stringify(canonical).encode()).hexdigest()


def _derivation_fingerprint(row: Mapping[str, Any]) -> tuple[Any, ...]:
  """Everything an order's lines are derived from. Compared after the claim (which freezes the row's financial fields), so a sync
  that changed a row between its derivation and its claim loses the day instead of posting stale lines against a row that now says
  something else."""

  def number(value: Any) -> float | None:
    return None if value is None else to_double(value)

  return (
    *(row[column] for column in ("row_type", "currency", "paid_date", "order_date", "payment_method", "is_paid", "customer_country", "ships_nothing")),
    *(number(row[column]) for column in ("total", "total_tax", "total_sek", "exchange_rate")),
    tuple((number(bucket["rate"]), number(bucket["net"]), number(bucket["tax"])) for bucket in row["vat_breakdown"] or []),
    # The store's cancel is a guard input, not a line input: only whether it refuses the order counts, so a status that moves on
    # does not.
    is_cancelled_without_refund(row),
  )


def webshop_day_description(date: str, store_label: str, payment_method: str) -> str:
  return f"Dagsförsäljning {date} {store_label} ({payment_method})"


def webshop_day_business_event(date: str, gross_sek: Decimal, vat_sek: Decimal, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """webshopDayBusinessEvent: the business event of a booked day (kind sale.webshop_order, the kind of the source type), recorded
  while POSTING_EVENTS is shadow or strict, never built while it is off. Pure. The order rows name the verifikat through
  journal_entry_id; the verifikat has no single source row."""
  evidence = link_basis["link_evidence"]
  return {
    "kind": "sale.webshop_order",
    "category": "income.sales",
    "occurredOn": date,
    "currency": "SEK",
    "amount": abs(gross_sek),
    "amountSek": abs(gross_sek),
    "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": abs(vat_sek)}] if vat_sek != 0 else [],
    "evidence": {
      "direction": "out" if gross_sek < 0 else "in",
      "link_basis": link_basis["link_basis"],
      **({"link_evidence": evidence} if evidence is not None else {}),
    },
    "pendingOperationId": (evidence or {}).get("pending_operation_id"),
    "mappingVersion": mapping_version("webshopOrder"),
    "jurisdiction": "SE",
  }


async def _load_day_rows(
  session: AsyncSession, company_id: str, input_: Mapping[str, Any], released_entry_ids: Sequence[str], log: Logger
) -> list[dict[str, Any]] | None:
  """The unbooked, paid rows of the day and payment method, oldest first: unbooked as the lists read it, so a row a storno released
  is among them. None when they cannot be read."""
  unbooked, params = where_webshop_order_booked("unbooked", released_entry_ids)
  params |= {"c": company_id, "limit": MAX_DAY_ROWS + 1, **{key: input_[key] for key in ("platform", "store_scope", "payment_method", "date")}}
  reviewed = ""
  if input_.get("expected_order_ids") is not None:
    reviewed = "AND id::text = ANY(:expected)"
    params["expected"] = [str(order_id) for order_id in input_["expected_order_ids"]]
  # A row belongs to its paid date, and to its order date only when it has none.
  read = await attempt(
    session,
    f"""SELECT * FROM webshop_orders
         WHERE company_id = CAST(:c AS uuid) AND platform = :platform AND store_scope = :store_scope AND payment_method = :payment_method
           AND is_paid AND invoice_id IS NULL AND COALESCE(paid_date, order_date) = CAST(CAST(:date AS text) AS date) AND {unbooked} {reviewed}
         ORDER BY created_at, order_number COLLATE "en-US-x-icu" LIMIT :limit""",
    params,
  )
  if read.error is not None:
    log.error("failed to read the webshop day", error=db_message(read.error))
    return None
  return [webshop_order_row(row) for row in read.rows]


def _skipped_out(order: Mapping[str, Any], code: str, **details: Any) -> dict[str, Any]:
  entry = get_error_entry(code)
  return {
    "webshop_order_id": order["id"],
    "order_number": order["order_number"],
    "row_type": order["row_type"],
    "code": code,
    "message_sv": entry.message_sv if entry else code,
    "message_en": entry.message_en if entry else code,
    **({"details": details} if details else {}),
  }


async def _archive_day_summary(
  session: AsyncSession,
  company_id: str,
  user_id: Any,
  *,
  input_: Mapping[str, Any],
  store_label: str,
  orders: Sequence[Mapping[str, Any]],
  lines: Lines,
  entry: Mapping[str, Any],
  entry_id: str,
  log: Logger,
) -> str | None:
  """Archive the dagssammanställning on the committed verifikat. Never raises: a missing underlag surfaces on the worklist."""
  try:
    settings = await attempt(session, "SELECT company_name, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": company_id})
    model = day_underlag.build_day_underlag_model(
      platform=input_["platform"],
      store_label=store_label,
      date=input_["date"],
      payment_method=input_["payment_method"],
      orders=orders,
      lines=lines,
      voucher_label=format_voucher(entry) if entry.get("voucher_series") and entry.get("voucher_number") else None,
    )
    rendered = await day_underlag.render_webshop_day_underlag_pdf(model, settings.first or {"company_name": None, "org_number": None}, today_iso_stockholm())
    async with session.begin_nested():
      document = await document_service.upload_document(
        session,
        user_id,
        company_id,
        {"name": rendered.filename, "buffer": rendered.bytes, "type": "application/pdf"},
        {
          "upload_source": "system",
          "journal_entry_id": entry_id,
          # The day's own summary on the day's own verifikat.
          "linkBasis": link_basis_columns("system_derived"),
          "extractionOwner": "none",
        },
      )
    return str(document["id"])
  except Exception as err:
    log.error("failed to archive the webshop day summary", error=repr(err), journalEntryId=entry_id)  # noqa: TRY400
    return None


class _DayClaims:
  """The day's order rows moved to its draft before the commit, and back when the day is lost. A row never booked is claimed from no
  verifikat, a released row from the reversed verifikat it names."""

  def __init__(self, session: AsyncSession, company_id: str, draft_id: str, orders: Sequence[Mapping[str, Any]], log: Logger) -> None:
    self._session, self._scope, self._log = session, {"c": company_id, "draft": draft_id}, log
    self._draft_id = draft_id
    self._groups: defaultdict[str | None, list[str]] = defaultdict(list)
    for order in orders:
      self._groups[order["journal_entry_id"]].append(order["id"])

  async def claim(self) -> int | None:
    """How many rows the draft claimed, None when a claim was refused. The claim guards both links plus the manual mark, like the
    single booking: a concurrent booking, invoice or mark on any row loses the day."""
    claimed_count = 0
    for claim_from, ids in self._groups.items():
      claimed = await attempt(
        self._session,
        """UPDATE webshop_orders SET journal_entry_id = CAST(:draft AS uuid)
            WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NOT DISTINCT FROM CAST(:claim_from AS uuid)
              AND invoice_id IS NULL AND manually_booked_at IS NULL
            RETURNING id""",
        self._scope | {"ids": ids, "claim_from": claim_from},
      )
      if claimed.error is not None:
        self._log.error("webshop day claim failed", error=db_message(claimed.error), entryId=self._draft_id)
        return None
      claimed_count += len(claimed.rows)
    return claimed_count

  async def give_up(self) -> None:
    """The day is lost: every claimed row is released, a released row to its reversed verifikat, never to nothing, and the draft is
    cancelled. The draft is not posted, so the freeze trigger lets the unlink through."""
    for claim_from, ids in self._groups.items():
      released = await attempt(
        self._session,
        """UPDATE webshop_orders SET journal_entry_id = CAST(:claim_from AS uuid)
            WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:draft AS uuid)""",
        self._scope | {"ids": ids, "claim_from": claim_from},
      )
      if released.error is not None:
        self._log.error("webshop day claim release failed", error=db_message(released.error), entryId=self._draft_id)
    await engine.cancel_failed_draft(self._session, self._draft_id)

  async def changed_since(self, orders: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Claimed rows are frozen now: the refusal when they no longer say what their lines were derived from (a sync between the read
    and the claim), or None."""
    read = await attempt(
      self._session, "SELECT * FROM webshop_orders WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:draft AS uuid)", self._scope
    )
    if read.error is not None:
      self._log.error("webshop day claim verification failed", error=db_message(read.error), entryId=self._draft_id)
      return _refused("WEBSHOP_DAY_BOOKING_FAILED")
    derived_from = {order["id"]: _derivation_fingerprint(order) for order in orders}
    rows = [webshop_order_row(row) for row in read.rows]
    changed = [row["id"] for row in rows if derived_from.get(row["id"]) != _derivation_fingerprint(row)]
    if changed or len(rows) != len(orders):
      return _refused("WEBSHOP_DAY_CHANGED", webshop_order_ids=changed)
    return None


async def book_webshop_day(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger = _log
) -> dict[str, Any]:
  """bookWebshopDay. `input_`: platform, store_scope, date (the Swedish calendar day: the orders' paid date, else their order date)
  and payment_method (as the store names it, e.g. shopify_payments); optionally expected_order_ids (the rows the approver saw; the
  booking is refused if any of them is gone or no longer books) and expected_lines_sha256 (day_lines_sha256 of the verifikat the
  approver saw; the booking is refused if the lines differ).

  `{ok: True, created: True, data[, warnings]}`, `{ok: True, dryRun: True, preview}` or `{ok: False, code[, details][, error]}`."""
  company, day = str(company_id), input_["date"]
  expected_ids, expected_sha256 = input_.get("expected_order_ids"), input_.get("expected_lines_sha256")

  released: dict[str, ReleasedWebshopBooking]
  try:
    released = await read_company_released_webshop_bookings(session, company)
  except Exception as err:
    log.error("failed to read the released webshop bookings", error=repr(err))  # noqa: TRY400
    return _refused("WEBSHOP_ORDER_READ_FAILED")
  rows = await _load_day_rows(session, company, input_, list(released), log)
  if rows is None:
    return _refused("WEBSHOP_ORDER_READ_FAILED")
  if len(rows) > MAX_DAY_ROWS:
    return _refused("WEBSHOP_DAY_TOO_MANY_ROWS", max=MAX_DAY_ROWS)
  if not rows:
    code = "WEBSHOP_DAY_EMPTY" if expected_ids is None else "WEBSHOP_DAY_CHANGED"
    return _refused(code, date=day, payment_method=input_["payment_method"])

  # A failed read aborts: falling back to no settings would book every order on 1686 and the Swedish accounts against the store's
  # own choices.
  settings = await attempt(
    session,
    "SELECT * FROM webshop_store_settings WHERE company_id = CAST(:c AS uuid) AND platform = :platform AND store_scope = :store_scope",
    {"c": company, "platform": input_["platform"], "store_scope": input_["store_scope"]},
  )
  if settings.error is not None:
    log.error("webshop day settings read failed", error=db_message(settings.error))
    return _refused("WEBSHOP_ORDER_READ_FAILED")

  # Read here for the released rows' placement; a day without a period is refused below, after its rows are known.
  fiscal_period_id = await engine.find_fiscal_period(session, company, day)

  orders: list[dict[str, Any]] = []
  order_lines: list[list[dict[str, Any]]] = []
  skipped: list[dict[str, Any]] = []
  # The series of the day's first released row, which the day is booked in.
  released_series: str | None = None
  for order in rows:
    # A released row books again in its reversed verifikat's series and fiscal year; one released elsewhere waits for the
    # single-order dialog.
    origin = released.get(order["journal_entry_id"]) if order["journal_entry_id"] else None
    if origin and fiscal_period_id and (origin.fiscal_period_id != fiscal_period_id or origin.voucher_series != (released_series or origin.voucher_series)):
      where = {"journal_entry_id": origin.id, "voucher_series": origin.voucher_series, "fiscal_period_id": origin.fiscal_period_id}
      skipped.append(_skipped_out(order, "WEBSHOP_ORDER_REBOOK_OTHER_SERIES_OR_YEAR", **where))
      continue
    derived = await derive_unattended_order_lines(session, company, order, settings.first, log, persist_fx=not dry_run)
    if not isinstance(derived, UnattendedLines):
      skipped.append(_skipped_out(order, derived.code or "WEBSHOP_ORDER_BOOKING_FAILED"))
      continue
    if origin:
      released_series = released_series or origin.voucher_series
    orders.append(derived.order)
    order_lines.append(derived.lines)

  # The approver saw these rows and no others: every one must still book.
  order_ids = [order["id"] for order in orders]
  missing = [str(order_id) for order_id in expected_ids or [] if str(order_id) not in order_ids]
  if missing:
    return _refused("WEBSHOP_DAY_CHANGED", webshop_order_ids=missing)
  if not orders:
    return _refused("WEBSHOP_DAY_NOTHING_BOOKABLE", skipped=skipped)

  store_label = orders[0]["store_label"] or input_["store_scope"]
  description = webshop_day_description(day, store_label, input_["payment_method"])
  lines = sum_day_lines(order_lines, description)
  balanced, total_debit, total_credit = engine.validate_balance(lines)
  if not balanced or not lines:
    log.error("webshop day lines do not balance", totalDebit=str(total_debit), totalCredit=str(total_credit))
    return _refused("WEBSHOP_DAY_BOOKING_FAILED")
  lines_sha256 = day_lines_sha256(lines)
  if expected_sha256 and expected_sha256 != lines_sha256:
    return _refused("WEBSHOP_DAY_CHANGED", lines_sha256=lines_sha256)

  if not fiscal_period_id:
    return _typed_failure(FiscalPeriodNotFoundError())
  lock = await public_v1.check_period_lock(session, company, day)
  if lock["locked"]:
    return _refused("PERIOD_LOCKED", **{key: lock[key] for key in ("reason", "fiscal_period_id") if key in lock}, entry_date=day)

  # Our own prefill accounts are added to the chart at commit (ensure_webshop_prefill_accounts), so the dry run does not refuse them.
  accounts = [line["account_number"] for line in lines]
  unresolvable = [account for account in await find_unresolvable_accounts(session, UUID(company), accounts) if account not in WEBSHOP_PREFILL_ACCOUNTS]
  if unresolvable:
    return _typed_failure(AccountsNotInChartError(unresolvable))

  refund_count = sum(order["row_type"] == "refund" for order in orders)
  entry_input: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": day,
    "description": description,
    "source_type": "webshop_order",
    # A released row's series; otherwise the default for webshop orders.
    **({"voucher_series": released_series} if released_series else {}),
    "notes": f"{len(orders) - refund_count} ordrar och {refund_count} återbetalningar. Underlag: dagssammanställning med varje order.",
    "lines": lines,
  }
  booked = [
    {"webshop_order_id": order["id"], "order_number": order["order_number"], "row_type": order["row_type"], "total_sek": order_gross_sek(order)}
    for order in orders
  ]
  warnings: list[dict[str, str]] = []
  if skipped:
    warnings.append(
      {
        "code": "WEBSHOP_DAY_ORDERS_SKIPPED",
        "message_sv": f"{len(skipped)} ordrar ingår inte och ligger kvar under Att bokföra. Bokför dem en och en.",
        "message_en": f"{len(skipped)} orders are not included and stay in To book. Book them one by one.",
      }
    )

  if dry_run:
    return {
      "ok": True,
      "dryRun": True,
      "preview": {
        "platform": input_["platform"],
        "store_scope": input_["store_scope"],
        "store_label": store_label,
        "date": day,
        "payment_method": input_["payment_method"],
        "order_ids": order_ids,
        "lines_sha256": lines_sha256,
        "booked": booked,
        "skipped": skipped,
        "journal_entry": to_entry_preview(entry_input),
        "warnings": [warning["code"] for warning in warnings],
        "will": "post one verifikat (source_type webshop_order) for these orders, link every order to it, and archive the dagssammanställning on it",
      },
    }

  await ensure_webshop_prefill_accounts(session, company, user_id, accounts, log)

  gross_sek = sum((order_gross_sek(order) for order in orders), Decimal(0))
  vat_sek = sum((order_vat_sek(order) for order in orders), Decimal(0))
  try:
    draft = await posting_port.draft_journal_entry(
      session,
      company,
      user_id,
      event=lambda: webshop_day_business_event(day, gross_sek, vat_sek, link_basis_columns("user_created")),
      input_=entry_input,
    )
  except Exception as err:
    if is_bookkeeping_error(err):
      return _typed_failure(err)
    log.error("webshop day draft failed", error=repr(err))  # noqa: TRY400
    return _refused("WEBSHOP_DAY_BOOKING_FAILED")
  draft_id = str(draft["id"])

  claims = _DayClaims(session, company, draft_id, orders, log)
  claimed_count = await claims.claim()
  if claimed_count != len(orders):
    await claims.give_up()
    if claimed_count is None:
      return _refused("WEBSHOP_DAY_BOOKING_FAILED")
    return _refused("WEBSHOP_DAY_CHANGED", claimed=claimed_count, expected=len(orders))
  refusal = await claims.changed_since(orders)
  if refusal is not None:
    await claims.give_up()
    return refusal

  try:
    committed: Mapping[str, Any] = await posting_port.commit_journal_entry(session, company, user_id, entry_id=draft_id)
  except Exception as err:
    # A commit whose answer was lost may still have posted: a posted voucher keeps its links (the freeze trigger refuses the unlink
    # anyway).
    landed = (
      await attempt(session, "SELECT id, status, voucher_series, voucher_number FROM journal_entries WHERE id = CAST(:id AS uuid)", {"id": draft_id})
    ).first
    if landed is None or landed["status"] != "posted":
      await claims.give_up()
      if is_bookkeeping_error(err):
        return _typed_failure(err)
      log.error("webshop day commit failed", error=repr(err), entryId=draft_id)  # noqa: TRY400
      return _refused("WEBSHOP_DAY_BOOKING_FAILED")
    log.warning("webshop day commit answered an error but the voucher is posted", entryId=draft_id)
    committed = landed

  underlag_id = await _archive_day_summary(
    session, company, user_id, input_=input_, store_label=store_label, orders=orders, lines=lines, entry=committed, entry_id=draft_id, log=log
  )
  if underlag_id is None:
    warnings.append(
      {
        "code": "WEBSHOP_DAY_UNDERLAG_NOT_ARCHIVED",
        "message_sv": "Verifikatet bokfördes men dagssammanställningen kunde inte arkiveras. Bifoga ett underlag från listan Saknar underlag.",
        "message_en": "The voucher was booked but the day summary could not be archived. Attach one from the missing-underlag list.",
      }
    )
  return {
    "ok": True,
    "created": True,
    "data": {
      "journal_entry_id": draft_id,
      "voucher_series": committed.get("voucher_series"),
      "voucher_number": committed.get("voucher_number"),
      "entry_date": day,
      "booked": booked,
      "skipped": skipped,
      "underlag_document_id": underlag_id,
    },
    **({"warnings": warnings} if warnings else {}),
  }
