"""Upsert service for webshop order rows: the single write path the platform syncs use (port of
src/lib/webshop-orders/ingest.ts, ported early by webshops.api.02).

Unlike the append-only transactions feed, order rows are living mirrors: status changes, date_paid arriving later, growing
refund totals and billing corrections all land as updates on (company_id, external_id). The boundary is the financial freeze:
once a row is booked (journal_entry_id) or invoiced (invoice_id), financial fields are immutable (DB trigger). This service
respects that application-side: a frozen row whose incoming financials differ gets remote_changed_after_freeze = true and only
its safe fields updated, so the sync never trips the trigger and divergence is surfaced instead of silently dropped.

Also owns:
- FX enrichment: non-SEK rows get exchange_rate/total_sek via Riksbanken (rate date = paid date, falling back to order date).
  Unresolved rates leave total_sek null; booking is blocked until a later sync resolves it.
- Legacy cross-marking: rows whose external_id already exists in the transactions feed (imported before the Orders switch-over)
  get legacy_transaction_id set, and the booking route refuses to double-book.
- Refund parenting: refund rows resolve parent_external_id to parent_order_id (parent in the same batch or already in the
  table)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.common.dates import add_days_iso
from api.common.js_error import error_message
from api.common.utils import chunk
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.logging import Logger
from api.money import round_ore, to_double
from api.supplier_invoices.rows import insert_rows, update_rows
from api.webshop_orders.book_order import webshop_order_row
from api.webshop_orders.types import WebshopOrderRemovalResult, WebshopOrderUpsert, WebshopOrderUpsertResult

_log: Logger = structlog.get_logger("webshop-orders/ingest")

_CHUNK_SIZE = 200
"""Batch size for selects/inserts."""

_FINANCIAL_FIELDS = ("total", "total_tax", "currency", "order_date", "paid_date", "is_paid", "payment_method")
"""Financial fields the freeze protects; compared to detect remote drift."""

_ADDRESS_FIELDS = ("customer_address_line1", "customer_address_line2", "customer_postal_code", "customer_city")
_CUSTOMER_FIELDS = ("customer_name", "customer_company", "customer_email", "customer_orgnr", "customer_country")
_SAFE_FIELDS = ("status", "refunded_total", "store_label", "connection_id")
"""Non-financial fields that keep syncing on every row, frozen or not."""

_EXISTING_COLUMNS = ", ".join(
  (
    "id, external_id, parent_order_id, journal_entry_id, invoice_id, manually_booked_at, legacy_transaction_id, remote_changed_after_freeze",
    *_FINANCIAL_FIELDS,
    *_SAFE_FIELDS,
    *_CUSTOMER_FIELDS,
    *_ADDRESS_FIELDS,
    "total_sek, exchange_rate, payment_method_title, gateway_reference, order_number, ships_nothing, vat_breakdown, line_items",
  )
)

_REMOVABLE = "is_paid = false AND journal_entry_id IS NULL AND invoice_id IS NULL AND manually_booked_at IS NULL AND legacy_transaction_id IS NULL"


def _is_frozen(row: Mapping[str, Any]) -> bool:
  """Rows whose financials must not be silently refreshed. Booked/invoiced rows are frozen by the DB trigger; manually marked rows
  (#1879) are treated the same APPLICATION-side: the user asserted "this row is covered by verifikat X", so a remote financial
  delta must surface as remote_changed_after_freeze (the same badge booked rows get) instead of mutating the row under that
  assertion and hiding the incremental business event forever."""
  return row["journal_entry_id"] is not None or row["invoice_id"] is not None or row["manually_booked_at"] is not None


def _same(a: Any, b: Any) -> bool:
  """`===` over a stored and an incoming value: numbers by their double (a jsonb float against a Decimal)."""
  if isinstance(a, Decimal | int | float) and isinstance(b, Decimal | int | float) and not isinstance(a, bool) and not isinstance(b, bool):
    return to_double(a) == to_double(b)
  return a == b


def _same_items(a: Sequence[Mapping[str, Any]], b: Sequence[Mapping[str, Any]], fields: Sequence[str]) -> bool:
  """Field-wise jsonb array comparison, never of the serialized text: jsonb does not preserve object key order. Array ORDER is
  preserved, so element-by-element comparison is exact."""
  return len(a) == len(b) and all(_same(x.get(field), y.get(field)) for x, y in zip(a, b, strict=True) for field in fields)


def _is_utc_day_of_same_instant(stored: str | None, incoming: str | None) -> bool:
  """Whether a stored order or paid date is the UTC day of the instant the incoming Swedish day was read from. Rows synced before
  the syncs read the Swedish calendar day (#58) hold the UTC day, which lags it by exactly one for an order placed between
  midnight and 01:00/02:00 Stockholm time. That is our reading changing, not the store. (A store-side edit moving a date exactly
  one day later passes too; the verifikat keeps its own date.)"""
  return stored is not None and incoming is not None and add_days_iso(stored, 1) == incoming


def _financials_differ(existing: Mapping[str, Any], incoming: Mapping[str, Any], *, frozen: bool = False) -> bool:
  """`frozen`: a booked row compares its dates with _is_utc_day_of_same_instant, so a row booked on the UTC day is not flagged as
  changed in the store after booking. Its verifikat keeps the date it was booked with."""
  for field in _FINANCIAL_FIELDS:
    before, after = existing[field], incoming[field]
    if _same(before, after):
      continue
    if frozen and field in ("order_date", "paid_date") and _is_utc_day_of_same_instant(before, after):
      continue
    return True
  return not _same_items(existing["vat_breakdown"], incoming["vat_breakdown"], ("rate", "net", "tax"))


def _json_number(value: Any) -> Any:
  """An amount as JSON.stringify writes it: 1000, not 1000.0."""
  if not isinstance(value, Decimal):
    return value
  return int(value) if value == value.to_integral_value() else float(value)


def _json_amounts(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  return [{key: _json_number(value) for key, value in item.items()} for item in items]


@dataclass(frozen=True, slots=True)
class _Fx:
  total_sek: Any
  exchange_rate: Any


async def _resolve_fx(session: AsyncSession, row: WebshopOrderUpsert, cache: dict[tuple[str, str], Decimal | None]) -> _Fx:
  """The SEK amount of one row, with a per-run (currency, date) cache. Unknown currencies and Riksbanken failures resolve to None:
  booking stays blocked, never a fake 1:1 rate."""
  currency = row["currency"].upper()
  if currency == "SEK":
    return _Fx(round_ore(row["total"]), 1)
  rate_date = row["paid_date"] if row["paid_date"] is not None else row["order_date"]
  key = (currency, rate_date)
  if key not in cache:
    try:
      result = await riksbanken.fetch_exchange_rate(currency, rate_date, session)
      cache[key] = result["rate"] if result else None
    except Exception as error:
      _log.warning("exchange rate fetch failed; row stays unbookable until resolved", currency=currency, rateDate=rate_date, message=error_message(error))
      cache[key] = None
  rate = cache[key]
  return _Fx(None, None) if rate is None else _Fx(sek_of_foreign(row["total"], rate), rate)


def _record_error(result: WebshopOrderUpsertResult | WebshopOrderRemovalResult, error: DBAPIError) -> None:
  result.errors += 1
  if result.first_error is None:
    result.first_error = {"message": db_message(error), "code": sqlstate(error)}


def _mirrored(incoming: WebshopOrderUpsert, fx: _Fx) -> dict[str, Any]:
  """The columns an unfrozen row mirrors from the store."""
  return {
    **{field: incoming[field] for field in (*_SAFE_FIELDS, *_CUSTOMER_FIELDS)},  # type: ignore[literal-required]
    **{field: incoming.get(field) for field in _ADDRESS_FIELDS},
    "order_number": incoming["order_number"],
    "is_paid": incoming["is_paid"],
    "order_date": incoming["order_date"],
    "paid_date": incoming["paid_date"],
    "currency": incoming["currency"].upper(),
    "total": incoming["total"],
    "total_tax": incoming["total_tax"],
    "total_sek": fx.total_sek,
    "exchange_rate": fx.exchange_rate,
    "vat_breakdown": _json_amounts(incoming["vat_breakdown"]),
    "line_items": _json_amounts(incoming["line_items"]),
    "ships_nothing": incoming.get("ships_nothing") is True,
    "payment_method": incoming["payment_method"],
    "payment_method_title": incoming["payment_method_title"],
    "gateway_reference": incoming["gateway_reference"],
  }


class _UpsertRun:
  """One upsert_webshop_orders call."""

  def __init__(self, session: AsyncSession, company_id: str, user_id: str) -> None:
    self.session = session
    self.company_id = company_id
    self.user_id = user_id
    self.result = WebshopOrderUpsertResult()
    self.fx_cache: dict[tuple[str, str], Decimal | None] = {}
    self.known_ids: dict[str, str] = {}
    """external_id -> row id, for refund parenting across chunks."""

  async def _fetch(self, statement: str, ids: list[str]) -> list[dict[str, Any]] | None:
    fetched = await attempt(self.session, statement, {"c": self.company_id, "ids": ids})
    if fetched.error is not None:
      _record_error(self.result, fetched.error)
      return None
    return [webshop_order_row(row) for row in fetched.rows]

  async def _update(self, row_id: str, update: Mapping[str, Any]) -> bool:
    written = await update_rows(
      self.session,
      "webshop_orders",
      update,
      "id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": row_id, "c": self.company_id},
      returning="id",
    )
    if written.error is not None:
      _record_error(self.result, written.error)
      return False
    self.result.updated += 1
    return True

  async def batch(self, batch: Sequence[WebshopOrderUpsert]) -> None:
    external_ids = [row["external_id"] for row in batch]
    parent_ids = [row["parent_external_id"] for row in batch if row["parent_external_id"] is not None and row["parent_external_id"] not in self.known_ids]
    stored = await self._fetch(
      f"SELECT {_EXISTING_COLUMNS} FROM webshop_orders WHERE company_id = CAST(:c AS uuid) AND external_id = ANY(CAST(:ids AS text[]))",
      list(dict.fromkeys([*external_ids, *parent_ids])),
    )
    if stored is None:
      return
    existing_by_external_id = {row["external_id"]: row for row in stored}
    self.known_ids.update({row["external_id"]: row["id"] for row in stored})

    # Legacy feed overlap for this batch, one query.
    legacy = await self._fetch(
      "SELECT id, external_id FROM transactions WHERE company_id = CAST(:c AS uuid) AND external_id = ANY(CAST(:ids AS text[]))", external_ids
    )
    if legacy is None:
      return
    legacy_by_external_id = {row["external_id"]: row["id"] for row in legacy}

    inserts: list[dict[str, Any]] = []
    for incoming in batch:
      existing = existing_by_external_id.get(incoming["external_id"])
      legacy_transaction_id = legacy_by_external_id.get(incoming["external_id"])
      parent_order_id = self.known_ids.get(incoming["parent_external_id"]) if incoming["parent_external_id"] else None
      if existing is None:
        inserts.append(
          {
            "company_id": self.company_id,
            "user_id": self.user_id,
            "platform": incoming["platform"],
            "store_scope": incoming["store_scope"],
            "row_type": incoming["row_type"],
            "parent_order_id": parent_order_id,
            "external_id": incoming["external_id"],
            "platform_order_id": incoming["platform_order_id"],
            **_mirrored(incoming, await _resolve_fx(self.session, incoming, self.fx_cache)),
            "legacy_transaction_id": legacy_transaction_id,
          }
        )
        if legacy_transaction_id:
          self.result.cross_marked += 1
      elif _is_frozen(existing):
        await self._refresh_frozen(existing, incoming)
      else:
        await self._refresh(existing, incoming, parent_order_id, legacy_transaction_id)

    if inserts:
      inserted = await insert_rows(self.session, "webshop_orders", inserts, returning="id, external_id")
      if inserted.error is not None:
        _record_error(self.result, inserted.error)
        _log.warning("webshop order insert batch failed", companyId=self.company_id, batchSize=len(inserts), code=sqlstate(inserted.error))
      else:
        self.result.inserted += len(inserted.rows)
        self.known_ids.update({row["external_id"]: str(row["id"]) for row in inserted.rows})

  async def _refresh_frozen(self, existing: Mapping[str, Any], incoming: WebshopOrderUpsert) -> None:
    drifted = _financials_differ(existing, incoming, frozen=True)
    update: dict[str, Any] = {field: incoming[field] for field in _SAFE_FIELDS}  # type: ignore[literal-required]
    changed = any(not _same(existing[field], update[field]) for field in _SAFE_FIELDS)
    if drifted and not existing["remote_changed_after_freeze"]:
      update["remote_changed_after_freeze"] = True
      changed = True
    # A booked row gets its country filled in once, never changed or cleared: rows booked before the sync read a country (Shopify,
    # crm#1032) get it on Hämta äldre ordrar, a known country stays the one the order was booked with, and a store that later
    # withholds addresses cannot erase it. Not a financial field, so the freeze trigger allows the write.
    if existing["customer_country"] is None and incoming["customer_country"] is not None:
      update["customer_country"] = incoming["customer_country"]
      changed = True
    if not changed:
      self.result.unchanged += 1
    elif await self._update(existing["id"], update) and drifted:
      self.result.frozen_flagged += 1

  async def _refresh(self, existing: Mapping[str, Any], incoming: WebshopOrderUpsert, parent_order_id: str | None, legacy_transaction_id: str | None) -> None:
    """Full refresh. FX is recomputed only when the money or dates moved, or to retry a previously unresolved rate."""
    needs_fx = _financials_differ(existing, incoming) or existing["total_sek"] is None
    fx = await _resolve_fx(self.session, incoming, self.fx_cache) if needs_fx else _Fx(existing["total_sek"], existing["exchange_rate"])
    update = _mirrored(incoming, fx)
    # Never null-out an already-resolved parent link (the parent may just be absent from this batch's lookup). A refund stored
    # before its order was is linked once the order is found, even when nothing else changed: the refund's guards read the order
    # through this link.
    new_parent_link = parent_order_id is not None and existing["parent_order_id"] != parent_order_id
    if parent_order_id is not None:
      update["parent_order_id"] = parent_order_id
    new_legacy_link = existing["legacy_transaction_id"] is None and legacy_transaction_id is not None
    if new_legacy_link:
      update["legacy_transaction_id"] = legacy_transaction_id
      self.result.cross_marked += 1

    # Every field the update writes must be compared here (the financial ones through needs_fx): a field written but not compared
    # makes its corrections silently drop as "unchanged".
    compared = (*_SAFE_FIELDS, *_CUSTOMER_FIELDS, *_ADDRESS_FIELDS, "order_number", "payment_method_title", "gateway_reference", "ships_nothing")
    if (
      not needs_fx
      and not new_legacy_link
      and not new_parent_link
      and all(_same(existing[field], update[field]) for field in compared)
      and _same_items(existing["line_items"], incoming["line_items"], ("name", "quantity", "total", "total_tax", "vat_rate"))
    ):
      self.result.unchanged += 1
      return
    await self._update(existing["id"], update)


async def upsert_webshop_orders(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, rows: Sequence[WebshopOrderUpsert]
) -> WebshopOrderUpsertResult:
  run = _UpsertRun(session, str(company_id), str(user_id))
  # Two phases: ALL order rows first, then refund rows. A refund's parent is resolved from known_ids, which is only populated once
  # the parent's insert has executed; mixing both row types in one batch would leave same-batch refunds unparented.
  for row_type in ("order", "refund"):
    for batch in chunk([row for row in rows if row["row_type"] == row_type], _CHUNK_SIZE):
      await run.batch(batch)
  return run.result


async def remove_webshop_orders(session: AsyncSession, company_id: UUID | str, external_ids: Sequence[str]) -> WebshopOrderRemovalResult:
  """Delete rows the store no longer considers money events (WooCommerce 'failed' payment attempts: failed checkouts sat forever as
  unbookable "Ej betald" rows). The freeze boundary applies to deletes as it does to updates, application-side here because the
  table has no delete-protection trigger:

  - a frozen row (booked / invoiced / manually marked) is never deleted;
  - a paid row is never deleted: money moved at some point, and a paid row is also the only kind that can have refund children
    (parent_order_id cascades, so deleting one could take a booked refund row with it);
  - a cross-marked row (legacy_transaction_id) is never deleted: the order may be booked via the retired transactions feed without
    any freeze column set on this row;
  - every guard is repeated ON THE DELETE STATEMENT itself, not only on the candidate select: a row booked between the select and
    the delete must survive, exactly like the conditional booking claim in book_order.py. The frozen-child veto select is defense
    in depth on top of the is_paid guard."""
  result = WebshopOrderRemovalResult()
  company = str(company_id)
  for batch in chunk(list(external_ids), _CHUNK_SIZE):
    candidates = await attempt(
      session,
      f"SELECT id FROM webshop_orders WHERE company_id = CAST(:c AS uuid) AND external_id = ANY(CAST(:ids AS text[])) AND {_REMOVABLE}",
      {"c": company, "ids": batch},
    )
    if candidates.error is not None:
      _record_error(result, candidates.error)
      continue
    candidate_ids = [row["id"] for row in candidates.rows]
    if not candidate_ids:
      continue

    frozen_children = await attempt(
      session,
      """
      SELECT parent_order_id FROM webshop_orders
      WHERE company_id = CAST(:c AS uuid) AND parent_order_id = ANY(CAST(:ids AS uuid[]))
        AND (journal_entry_id IS NOT NULL OR invoice_id IS NOT NULL OR manually_booked_at IS NOT NULL)
      """,
      {"c": company, "ids": candidate_ids},
    )
    if frozen_children.error is not None:
      _record_error(result, frozen_children.error)
      continue
    vetoed = {row["parent_order_id"] for row in frozen_children.rows}
    deletable_ids = [row_id for row_id in candidate_ids if row_id not in vetoed]
    if not deletable_ids:
      continue

    deleted = await attempt(
      session,
      f"DELETE FROM webshop_orders WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND {_REMOVABLE} RETURNING id",
      {"c": company, "ids": deletable_ids},
    )
    if deleted.error is not None:
      _record_error(result, deleted.error)
      _log.warning("webshop order removal batch failed", companyId=company, batchSize=len(deletable_ids), code=sqlstate(deleted.error))
      continue
    result.removed += len(deleted.rows)
    if deleted.rows:
      # Hard delete of financial staging rows: the log is the only record of what was removed and by which process (ISO A.8.10),
      # since pre-bokföring rows carry no behandlingshistorik.
      _log.info(
        "webshop order rows removed (store reports order failed)",
        companyId=company,
        deletedIds=[str(row["id"]) for row in deleted.rows],
        requestedExternalIds=batch,
      )
  return result
