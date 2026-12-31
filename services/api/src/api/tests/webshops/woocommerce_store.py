"""A connected WooCommerce store for the sync tests (webshops.api.04): wc/v3 orders, the pages the store answers in order, and the
skipped-orders list another run may write to between this run's read and write. The connection, the orders and the list are real
rows; the store's API is the double."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import DbResult
from api.bookkeeping.rows import pg_row
from api.models.user import User
from api.settings import settings
from api.tests.webshops.conftest import insert, row
from api.woocommerce import api_client
from api.woocommerce.credentials import encrypt_credential
from api.woocommerce.repository import WooCommerceRepository
from api.woocommerce.types import SkippedCurrencyOrder, WooOrder, WooRefund
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

CONNECTED = datetime(2026, 7, 1, tzinfo=UTC)
SCOPE = "shop.example.se"
SKIPPED_KEY = f"skipped_currency_orders:{SCOPE}"
_CONNECTIONS = "woocommerce_connections"
_STORE_LIST = text(
  "INSERT INTO extension_data (user_id, company_id, extension_id, key, value, updated_at) VALUES (:u, :c, 'woocommerce', :k, :v, :at)"
).bindparams(bindparam("v", type_=JSONB))


def make_order(**overrides: Any) -> WooOrder:
  order: Any = {
    "id": 1042,
    "number": "1042",
    "status": "processing",
    "currency": "sek",
    "total": "1250.00",
    "total_tax": "250.00",
    "prices_include_tax": True,
    "date_created_gmt": "2026-08-01T09:00:00",
    "date_modified_gmt": "2026-08-01T09:05:00",
    "date_paid_gmt": "2026-08-01T09:04:30",
    "payment_method": "stripe",
    "payment_method_title": "Kortbetalning",
    "transaction_id": "pi_abc123",
    "refunds": [],
    "billing": {"first_name": "Test", "last_name": "Person", "company": "Testbolaget AB", "email": "kund@example.se"},
    "line_items": [item("Produkt A", "1000.00", "250.00", tax_id=3, quantity=2)],
    "tax_lines": [tax_line(3, 25, "250.00")],
    "shipping_lines": [],
    "meta_data": [],
    **overrides,
  }
  return order


def item(name: str, total: str, tax: str, *, tax_id: int | None = None, quantity: int = 1) -> dict[str, Any]:
  """A product line, shipping line or fee; `taxes` empty without a `tax_id`."""
  return {"id": 1, "name": name, "quantity": quantity, "total": total, "total_tax": tax, "taxes": [] if tax_id is None else [{"id": tax_id, "total": tax}]}


def tax_line(rate_id: int, rate: float, tax: str) -> dict[str, Any]:
  return {"rate_id": rate_id, "rate_percent": rate, "label": f"Moms {rate}%", "tax_total": tax, "shipping_tax_total": "0.00"}


def make_refund(**overrides: Any) -> WooRefund:
  refund: Any = {"id": 77, "amount": "250.00", "reason": "Retur", "date_created_gmt": "2026-08-03T10:00:00", **overrides}
  return refund


def stored_entry(order_id: int, *, day: str = "2026-07-15", seen_at: str = "2026-07-15T00:00:00.000Z") -> SkippedCurrencyOrder:
  return {"order_id": order_id, "order_number": str(order_id), "order_date": day, "currency": "??", "first_seen_at": seen_at, "last_seen_at": seen_at}


class SkippedList:
  """The store's skipped-orders row, and the other run that writes it."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.after_read: list[Callable[[], Awaitable[None]]] = []
    """What another run does right after this run's next reads."""
    self.reads = 0
    self._version = CONNECTED
    read = WooCommerceRepository.skipped_orders_row

    async def interleaved(repository: WooCommerceRepository, key: str) -> DbResult:
      self.reads += 1
      answer = await read(repository, key)
      if self.after_read:
        await self.after_read.pop(0)()
      return answer

    monkeypatch.setattr(WooCommerceRepository, "skipped_orders_row", interleaved)

  async def store(self, *orders: SkippedCurrencyOrder) -> None:
    """Another run's write. The row is replaced: the test is one transaction, in which now() (the update trigger's version) stands
    still."""
    self._version += timedelta(seconds=1)
    await self.session.execute(text("DELETE FROM extension_data WHERE company_id = :c AND key = :k"), {"c": self.company, "k": SKIPPED_KEY})
    values = {"u": self.user.id, "c": self.company, "k": SKIPPED_KEY, "v": {"orders": list(orders)}, "at": self._version}
    await self.session.execute(_STORE_LIST, values)

  def then_store(self, *orders: SkippedCurrencyOrder) -> None:
    async def write() -> None:
      await self.store(*orders)

    self.after_read.append(write)

  async def orders(self) -> list[dict[str, Any]] | None:
    """The stored list, None without a row."""
    found = await self.session.execute(text("SELECT value FROM extension_data WHERE company_id = :c AND key = :k"), {"c": self.company, "k": SKIPPED_KEY})
    value = found.scalar_one_or_none()
    return None if value is None else value["orders"]

  async def ids(self) -> list[int]:
    return [entry["order_id"] for entry in await self.orders() or []]


class WooStore:
  """The connected store: its pages, answered in order (then empty ones), and its refunds by order id."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.pages: list[list[WooOrder] | Exception] = []
    self.asked: list[tuple[str, int]] = []
    """(modified_after, page) of every list call."""
    self.refunds: dict[int, list[WooRefund] | Exception] = {}
    self.refunds_asked: list[int] = []
    self.delay = 0.0
    self.cursors: list[datetime] = []
    """Every cursor the run persisted."""

    async def list_orders_page(_creds: Any, *, modified_after: str, page: int) -> list[WooOrder]:
      self.asked.append((modified_after, page))
      await asyncio.sleep(self.delay)
      answer = self.pages.pop(0) if self.pages else []
      if isinstance(answer, Exception):
        raise answer
      return answer

    async def list_order_refunds(_creds: Any, order_id: int) -> list[WooRefund]:
      self.refunds_asked.append(order_id)
      answer = self.refunds.get(order_id, [])
      if isinstance(answer, Exception):
        raise answer
      return answer

    update_connection = WooCommerceRepository.update_connection

    async def recorded(repository: WooCommerceRepository, connection_id: str, **columns: Any) -> None:
      if "last_order_synced_at" in columns:
        self.cursors.append(columns["last_order_synced_at"])
      await update_connection(repository, connection_id, **columns)

    monkeypatch.setattr(settings, "WOOCOMMERCE_CREDENTIALS_ENCRYPTION_KEY", "test-key")
    monkeypatch.setattr(api_client, "list_orders_page", list_orders_page)
    monkeypatch.setattr(api_client, "list_order_refunds", list_order_refunds)
    monkeypatch.setattr(WooCommerceRepository, "update_connection", recorded)

  async def connect(self, **columns: Any) -> dict[str, Any]:
    values = {
      "company_id": self.company,
      "user_id": self.user.id,
      "store_url": f"https://{SCOPE}",
      "store_name": "Testbutiken",
      "consumer_key_encrypted": encrypt_credential("ck_test"),
      "consumer_secret_encrypted": encrypt_credential("cs_test"),
      "status": "active",
      "browser_confirmed_at": CONNECTED,
      "currency": "SEK",
      "error_message": "Senaste felet",
      "connected_at": CONNECTED,
      "created_at": CONNECTED,
      **columns,
    }
    return await self.connection(await insert(self.session, _CONNECTIONS, **values))

  async def connection(self, connection_id: Any) -> dict[str, Any]:
    return pg_row(await row(self.session, _CONNECTIONS, connection_id))

  async def orders(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM webshop_orders WHERE company_id = :c ORDER BY external_id"), {"c": self.company})
    return [dict(r) for r in rows.mappings()]
