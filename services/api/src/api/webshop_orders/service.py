"""Webshop orders for the machine doors (v1 and MCP, lib/operations/webshop-orders.ts): list the synced order rows, read one with
the booking the dialog would prefill, and book one with the caller's own lines (port of src/lib/webshop-orders/service.ts).

The booking itself is book_webshop_order (book_order.py), the dashboard dialog's own write path: same guards, same race-free claim,
same orderunderlag on the verifikat. What this module adds is what an agent has no dialog for: the defaults the dialog fills in
(entry date, period, description) and a dry run that refuses exactly what the commit would, without writing, so a staged booking
previews the verifikat it posts.

Every function answers as book_day.book_webshop_day does: `{ok: True, data[, created][, warnings]}`, `{ok: True, dryRun: True,
preview}` or `{ok: False, code[, details][, error][, messageSv]}`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_validation import find_unresolvable_accounts
from api.accounts.ops import attempt, db_message
from api.bookkeeping import engine
from api.bookkeeping.entry_preview import to_entry_preview
from api.bookkeeping.service import (
  AccountsNotInChartError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  JournalEntryNotBalancedError,
  is_bookkeeping_error,
)
from api.common.error_messages import get_error_message
from api.logging import Logger
from api.public_v1 import service as public_v1
from api.webshop_orders import order_bank_row
from api.webshop_orders.book_order import (
  assert_order_bookable,
  book_webshop_order,
  load_webshop_order,
  place_order_booking,
  resolve_order_fx,
  webshop_order_row,
)
from api.webshop_orders.booking_lines import (
  WEBSHOP_PREFILL_ACCOUNTS,
  OrderBooking,
  build_order_booking,
  default_entry_date,
  order_booking_description,
  resolve_booking_warnings,
  resolve_payment_account,
  route_order,
  unsupported_swedish_rates,
)
from api.webshop_orders.booking_status import where_webshop_order_booked
from api.webshop_orders.released_booking import read_company_released_webshop_bookings, read_released_webshop_bookings

_log: Logger = structlog.get_logger("webshop-orders.service")

type Outcome = dict[str, Any]
type Warnings = list[dict[str, str]]

DEFAULT_LIMIT = 50


def _refused(code: str, **details: Any) -> Outcome:
  return {"ok": False, "code": code, **({"details": details} if details else {})}


def _typed_failure(error: Any) -> Outcome:
  return {"ok": False, "code": error.code, "error": error}


# ── Advisories ───────────────────────────────────────────────────────────────────────────────────────────────────

# Code: (Swedish, English). Those the booking dialog shows too are its own texts (messages webshop_orders.warning_*).
_WARNING_TEXT: Mapping[str, tuple[str, str]] = MappingProxyType(
  {
    "country_outside_sweden": (
      "Ordern har ett land utanför Sverige som butiken inte har valt konton för. Välj konton efter hur försäljningen beskattas (OSS, "
      + "export eller VOEC); de föreslagna kontona är för svensk försäljning.",
      "The order has a country outside Sweden that the store has not chosen accounts for. Choose accounts by how the sale is taxed (OSS, "
      + "export or VOEC); the suggested accounts are for Swedish sales.",
    ),
    "country_unknown": (
      "Ordern saknar leveransland, och butiken har valt konton för försäljning utanför Sverige. Förslaget använder de svenska kontona; "
      + "kontrollera vart ordern gick innan den bokförs.",
      "The order has no destination country, and the store has chosen accounts for sales outside Sweden. The suggestion uses the Swedish "
      + "accounts; check where the order went before booking it.",
    ),
    "zero_rate_foreign": (
      "Ordern har momsfri försäljning till kund utanför Sverige. Förslaget använder 3004 (övrig momsfri); export- eller EU-försäljning "
      + "ska normalt bokas på 31xx/33xx-konton. Justera raderna vid behov.",
      "The order has VAT-free sales to a customer outside Sweden. The suggestion uses 3004 (other VAT-free); export or EU sales normally "
      + "belong on 31xx/33xx accounts. Adjust the lines if needed.",
    ),
    "foreign_vat": (
      "Ordern är i utländsk valuta med moms. Kontrollera att svensk utgående moms är rätt: vid EU-försäljning över tröskelvärdet (OSS) "
      + "ska momsen inte redovisas via 2611-serien.",
      "The order is in a foreign currency with VAT. Verify that Swedish output VAT is correct: for EU sales above the threshold (OSS), "
      + "VAT should not be reported through the 2611 series.",
    ),
    "unsupported_vat_rate": (
      "Ordern har en momssats som inte är svensk. Förslaget lägger den på 25 %-kontona och måste ändras.",
      "The order has a VAT rate that is not Swedish. The suggestion puts it on the 25 % accounts and must be changed.",
    ),
    "vat_breakdown_missing": (
      "Butiken skickade ingen momsuppdelning. Momssatsen i förslaget är härledd ur beloppen och måste kontrolleras.",
      "The store sent no VAT breakdown. The VAT rate in the suggestion is inferred from the amounts and must be checked.",
    ),
    "vat_breakdown_gap": (
      "Orderns belopp skiljer sig från momsuppdelningen med mer än öresavrundning, och skillnaden går inte att lägga på en enda momssats."
      + " Förslaget tar inte med skillnaden och balanserar inte: lägg till rader för den innan ordern bokförs.",
      "The order total differs from its VAT breakdown by more than öre rounding, and the difference cannot be put on a single VAT rate. "
      + "The suggestion leaves the difference out and does not balance: add lines for it before booking the order.",
    ),
    "invoice_mode_method": (
      "Betalsättet är markerat som fakturaflöde för butiken. Överväg Skapa faktura i stället för att bokföra direkt.",
      "This payment method is marked as invoice flow for the store. Consider Create invoice instead of booking directly.",
    ),
  }
)


def _warning(code: str) -> dict[str, str]:
  message_sv, message_en = _WARNING_TEXT[code]
  return {"code": code, "message_sv": message_sv, "message_en": message_en}


def webshop_order_warnings(order: Mapping[str, Any], settings: Mapping[str, Any] | None) -> Warnings:
  """webshopOrderWarnings: the advisories a person booking this order should read, never blocking: the hints the booking dialog
  shows plus the ones only an unattended caller needs (a destination outside Sweden, a non-Swedish VAT rate, an inferred VAT
  split)."""
  codes: list[str] = []
  country = (order["customer_country"] or "").upper()
  # The store's country rules answer the question for the buckets they cover; the hint stays for the rest, and for platforms they do
  # not apply to.
  routing = route_order(order, settings)
  if country and country != "SE" and (routing.country is None or routing.unrouted_rates):
    codes.append("country_outside_sweden")
  # country_not_routed is the same advisory as country_outside_sweden, under the code agents already know.
  codes += [code for code in resolve_booking_warnings(order, settings) if code != "country_not_routed"]
  if not order["vat_breakdown"]:
    codes.append("vat_breakdown_missing")
  elif unsupported_swedish_rates(routing):
    codes.append("unsupported_vat_rate")
  if order["row_type"] == "order" and resolve_payment_account(order, settings)["invoiceMode"]:
    codes.append("invoice_mode_method")
  booking = _suggested_booking(order, settings)
  if booking is not None and booking.gap is not None and booking.gap.booked is None:
    codes.append("vat_breakdown_gap")
  return [_warning(code) for code in codes]


def _suggested_booking(order: Mapping[str, Any], settings: Mapping[str, Any] | None) -> OrderBooking | None:
  """The dialog's prefill, or None while a non-SEK order has no exchange rate (the builder refuses to guess one, and the dialog
  shows no lines either)."""
  try:
    return build_order_booking(order=order, settings=settings)
  except ValueError:
    return None


# ── List ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_LIST_FILTERS = {
  "platform": "platform = :platform",
  "row_type": "row_type = :row_type",
  "from": "order_date >= CAST(CAST(:from AS text) AS date)",
  "to": "order_date <= CAST(CAST(:to AS text) AS date)",
  "country": "customer_country = upper(:country)",
}


async def list_webshop_orders(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], *, log: Logger = _log) -> Outcome:
  """listWebshopOrders: input booked? (booked, unbooked), platform?, row_type?, from?, to?, country?, limit?, offset?; data {orders,
  total, releasedEntryIds}, the last the listed orders' verifikat that a storno released (is_webshop_booking_released)."""
  company = str(company_id)
  booked = input_.get("booked")
  given = {key: input_[key] for key in _LIST_FILTERS if input_.get(key)}
  conditions = ["company_id = CAST(:c AS uuid)", *(_LIST_FILTERS[key] for key in given)]
  params: dict[str, Any] = {"c": company, **given}
  released: list[str] | None = None
  try:
    # The booked split needs the company's released verifikat before the query; without it, the page's own are read after.
    if booked:
      released = list(await read_company_released_webshop_bookings(session, company))
      # "booked" is every exit that books, never a voided row; "unbooked" the open set.
      split, split_params = where_webshop_order_booked(booked, released)
      conditions.append(split)
      params |= split_params
  except Exception as err:
    log.error("failed to read released webshop bookings", error=repr(err))  # noqa: TRY400
    return _refused("WEBSHOP_ORDER_READ_FAILED")

  where = " AND ".join(conditions)
  limit = DEFAULT_LIMIT if input_.get("limit") is None else input_["limit"]
  page = await attempt(
    session,
    f"SELECT * FROM webshop_orders WHERE {where} ORDER BY order_date DESC, created_at DESC LIMIT :limit OFFSET :offset",
    params | {"limit": limit, "offset": input_.get("offset") or 0},
  )
  total = await attempt(session, f"SELECT count(*) AS n FROM webshop_orders WHERE {where}", params)
  if (error := page.error or total.error) is not None:
    log.error("failed to list webshop orders", error=db_message(error))
    return _refused("WEBSHOP_ORDER_READ_FAILED")

  orders = [webshop_order_row(row) for row in page.rows]
  named = [order["journal_entry_id"] for order in orders]
  if released is None:
    try:
      released = list(await read_released_webshop_bookings(session, company, named))
    except Exception as err:
      log.error("failed to read released webshop bookings", error=repr(err))  # noqa: TRY400
      return _refused("WEBSHOP_ORDER_READ_FAILED")
  return {
    "ok": True,
    "data": {"orders": orders, "total": total.rows[0]["n"], "releasedEntryIds": [entry_id for entry_id in released if entry_id in named]},
  }


# ── Get ──────────────────────────────────────────────────────────────────────────────────────────────────────────


async def _load_store_settings(session: AsyncSession, company_id: str, order: Mapping[str, Any]) -> dict[str, Any] | None:
  """The settings of the order's store. A failed read is no settings, as the TS read it."""
  read = await attempt(
    session,
    "SELECT * FROM webshop_store_settings WHERE company_id = CAST(:c AS uuid) AND platform = :platform AND store_scope = :store_scope",
    {"c": company_id, "platform": order["platform"], "store_scope": order["store_scope"]},
  )
  return read.first


async def get_webshop_order(session: AsyncSession, company_id: UUID | str, webshop_order_id: str, *, log: Logger = _log) -> Outcome:
  """getWebshopOrder: data {order, released, suggestion, warnings}. `released`: a storno released the order from the verifikat it
  names (is_webshop_booking_released). The suggestion's `lines` are None while a non-SEK order has no exchange rate: booking is
  blocked until it resolves."""
  company = str(company_id)
  order = await load_webshop_order(session, company, webshop_order_id)
  if order is None:
    return _refused("WEBSHOP_ORDER_NOT_FOUND", webshop_order_id=webshop_order_id)
  entry_id = order["journal_entry_id"]
  try:
    released = bool(entry_id) and entry_id in await read_released_webshop_bookings(session, company, [entry_id])
  except Exception as err:
    log.error("failed to read released webshop bookings", error=repr(err))  # noqa: TRY400
    return _refused("WEBSHOP_ORDER_READ_FAILED")
  settings = await _load_store_settings(session, company, order)
  payment = resolve_payment_account(order, settings)
  booking = _suggested_booking(order, settings)
  entry_date = default_entry_date(order)
  return {
    "ok": True,
    "data": {
      "order": order,
      "released": released,
      "suggestion": {
        "entry_date": entry_date,
        "fiscal_period_id": await engine.find_fiscal_period(session, company, entry_date),
        "description": order_booking_description(order),
        "payment_account": payment["account"],
        "payment_account_mapped": payment["mapped"],
        "lines": None if booking is None else booking.lines,
      },
      "warnings": webshop_order_warnings(order, settings),
    },
  }


# ── Book ─────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _PreparedBooking:
  order: dict[str, Any]
  fiscal_period_id: str
  entry_date: str
  description: str


async def _resolve_period(session: AsyncSession, company_id: str, fiscal_period_id: str | None, entry_date: str) -> str | Outcome:
  """The caller's fiscal period when it holds the entry date, else the open one covering the date."""
  if not fiscal_period_id:
    return await engine.find_fiscal_period(session, company_id, entry_date) or _typed_failure(FiscalPeriodNotFoundError())
  read = await attempt(
    session,
    """SELECT name, period_start, period_end FROM fiscal_periods
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
    {"id": fiscal_period_id, "c": company_id},
  )
  if read.first is None:
    return _typed_failure(FiscalPeriodNotFoundError())
  start, end = read.first["period_start"].isoformat(), read.first["period_end"].isoformat()
  if not start <= entry_date <= end:
    return _typed_failure(EntryDateOutsideFiscalPeriodError(entry_date, read.first["name"], start, end))
  return fiscal_period_id


async def _prepare_booking(session: AsyncSession, company_id: str, input_: Mapping[str, Any], log: Logger) -> _PreparedBooking | Outcome:
  """Everything the commit would refuse, checked without writing: the order's state, its exchange rate, the lines, the period and its
  locks, and the accounts. A prefill account the commit adds to the chart itself (ensure_webshop_prefill_accounts) is not refused
  here, so the dry run and the commit agree."""
  order = await load_webshop_order(session, company_id, input_["webshop_order_id"])
  if order is None:
    return _refused("WEBSHOP_ORDER_NOT_FOUND", webshop_order_id=input_["webshop_order_id"])
  failure = await assert_order_bookable(session, company_id, order)
  if failure is not None:
    return {"ok": False, **failure}
  resolved = await resolve_order_fx(session, company_id, order, log, persist=False)
  if resolved is None:
    return _refused("WEBSHOP_ORDER_FX_UNRESOLVED", currency=order["currency"])

  lines = input_["lines"]
  try:
    engine.assert_lines_well_formed(lines)
  except Exception as err:
    return _typed_failure(err)
  balanced, total_debit, total_credit = engine.validate_balance(lines)
  if not balanced:
    return _typed_failure(JournalEntryNotBalancedError(total_debit, total_credit, "draft"))

  entry_date = default_entry_date(resolved) if input_.get("entry_date") is None else input_["entry_date"]
  period = await _resolve_period(session, company_id, input_.get("fiscal_period_id"), entry_date)
  if isinstance(period, dict):
    return period
  lock = await public_v1.check_period_lock(session, company_id, entry_date)
  if lock["locked"]:
    named = {"fiscal_period_id": lock["fiscal_period_id"]} if "fiscal_period_id" in lock else {}
    return _refused("PERIOD_LOCKED", reason=lock["reason"], **named, entry_date=entry_date)

  # A released order books again in its reversed verifikat's series and fiscal year: the commit's own placement, so the dry run
  # refuses it too.
  try:
    placed = await place_order_booking(session, company_id, resolved, fiscal_period_id=period, voucher_series=input_.get("voucher_series"))
  except Exception as err:
    log.error("webshop order placement read failed", error=repr(err))  # noqa: TRY400
    return _refused("WEBSHOP_ORDER_READ_FAILED")
  if placed.failure is not None:
    return {"ok": False, **placed.failure}

  unresolvable = await find_unresolvable_accounts(session, UUID(company_id), [line["account_number"] for line in lines])
  unresolvable = [number for number in unresolvable if number not in WEBSHOP_PREFILL_ACCOUNTS]
  if unresolvable:
    return _typed_failure(AccountsNotInChartError(unresolvable))

  description = order_booking_description(resolved) if input_.get("description") is None else input_["description"]
  return _PreparedBooking(resolved, period, entry_date, description)


def _book_failure(outcome: Mapping[str, Any], log: Logger) -> Outcome:
  match outcome["kind"]:
    case "not_found":
      return _refused("WEBSHOP_ORDER_NOT_FOUND")
    case "not_bookable":
      return {"ok": False, **outcome["failure"]}
    case "fx_unresolved":
      return _refused("WEBSHOP_ORDER_FX_UNRESOLVED", currency=outcome["currency"])
    case "bank_row_refused":
      return {"ok": False, "code": outcome["code"], "details": outcome["details"]}
    case "claimed_elsewhere":
      return _refused("WEBSHOP_ORDER_ALREADY_BOOKED")
    case "claim_error":
      return _refused("WEBSHOP_ORDER_BOOKING_FAILED")
  error = outcome["error"]
  if is_bookkeeping_error(error):
    return _typed_failure(error)
  log.error(f"webshop order {outcome['stage']} failed", error=repr(error))
  return {"ok": False, "code": "WEBSHOP_ORDER_BOOKING_FAILED", "messageSv": get_error_message(error, context="transaction")}


async def _booking_preview(session: AsyncSession, company_id: str, prepared: _PreparedBooking, input_: Mapping[str, Any], log: Logger) -> Outcome:
  order = prepared.order
  # The bank row the approval links: the same check the commit runs before it posts, so the dry run refuses what the approval would.
  bank_row: dict[str, Any] = {}
  if input_.get("transaction_id"):
    checked = await order_bank_row.check_order_bank_row(session, company_id, order, input_["lines"], input_["transaction_id"], log)
    if not checked["ok"]:
      return {"ok": False, "code": checked["code"], "details": checked["details"]}
    row = checked["row"]
    bank_row = {
      "transaction_id": row["transaction_id"],
      "transaction_date": row["date"],
      "transaction_amount": row["amount"],
      "transaction_currency": row["currency"],
      "transaction_description": row["description"],
      "bank_account": row["account_number"],
    }
  settings = await _load_store_settings(session, company_id, order)
  shown = ("order_number", "platform", "row_type", "customer_country", "currency", "total", "total_sek")
  return {
    "ok": True,
    "dryRun": True,
    "preview": {
      "webshop_order_id": order["id"],
      **{column: order[column] for column in shown},
      **bank_row,
      "journal_entry": to_entry_preview(
        {
          "fiscal_period_id": prepared.fiscal_period_id,
          "entry_date": prepared.entry_date,
          "description": prepared.description,
          "lines": input_["lines"],
        }
      ),
      "warnings": [warning["code"] for warning in webshop_order_warnings(order, settings)],
      "will": (
        "post this verifikat (source_type webshop_order) linked to the order, archive the orderunderlag on it, and link the bank transaction to it"
        if bank_row
        else "post this verifikat (source_type webshop_order) linked to the order, and archive the orderunderlag on it"
      ),
    },
  }


async def book_webshop_order_with_lines(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger = _log
) -> Outcome:
  """bookWebshopOrderWithLines: input webshop_order_id, lines, entry_date?, fiscal_period_id?, description?, voucher_series?, notes?
  and transaction_id?, the bank row that paid the order, linked to the verifikat once it is posted (crm#1993).

  Data {webshop_order_id, journal_entry_id, voucher_series, voucher_number, entry_date, underlag_archived} and, when transaction_id
  was given, transaction_link {transaction_id, linked, refusal}: the link door's refusal, None when the row was linked."""
  company = str(company_id)
  prepared = await _prepare_booking(session, company, input_, log)
  if isinstance(prepared, dict):
    return prepared
  if dry_run:
    return await _booking_preview(session, company, prepared, input_, log)

  outcome = await book_webshop_order(
    session,
    company,
    user_id,
    prepared.order["id"],
    {
      "fiscal_period_id": prepared.fiscal_period_id,
      "entry_date": prepared.entry_date,
      "description": prepared.description,
      "lines": input_["lines"],
      "voucher_series": input_.get("voucher_series"),
      "notes": input_.get("notes"),
    },
    log,
    transaction_id=input_.get("transaction_id"),
  )
  if not outcome["ok"]:
    return _book_failure(outcome, log)

  warnings: Warnings = []
  if not outcome["underlag_archived"]:
    warnings.append(
      {
        "code": "WEBSHOP_ORDER_UNDERLAG_NOT_ARCHIVED",
        "message_sv": "Verifikatet bokfördes men orderunderlaget kunde inte arkiveras. Bifoga ett underlag från listan Saknar underlag.",
        "message_en": "The voucher was booked but the order underlag could not be archived. Attach one from the missing-underlag list.",
      }
    )
  entry = outcome["journal_entry"]
  data = {
    "webshop_order_id": prepared.order["id"],
    "journal_entry_id": outcome["journal_entry_id"],
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    "entry_date": prepared.entry_date,
    "underlag_archived": outcome["underlag_archived"],
  }
  # The booking stands whatever the link answers: a refused link is said in the answer (data and warning), and the row is linked by
  # hand afterwards.
  link = outcome.get("transaction_link")
  if link:
    refusal = None if link["linked"] else {key: link[key] for key in ("code", "message_sv", "message_en")}
    data["transaction_link"] = {"transaction_id": link["transaction_id"], "linked": link["linked"], "refusal": refusal}
    if refusal is not None:
      warnings.append(
        {
          "code": "WEBSHOP_ORDER_TRANSACTION_NOT_LINKED",
          "message_sv": f"Verifikatet bokfördes, men banktransaktionen kopplades inte till det: {refusal['message_sv']} "
          + "Koppla transaktionen till verifikatet när det är åtgärdat.",
          "message_en": f"The voucher was booked, but the bank transaction was not linked to it: {refusal['message_en']} "
          + "Link it with gnubok_link_transaction_to_journal_entry once that is resolved.",
        }
      )
  return {"ok": True, "created": True, "data": data, **({"warnings": warnings} if warnings else {})}
