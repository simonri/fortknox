"""The WooCommerce integration's database access for its extension routes (extension.py) and its order sync."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Executable, delete, insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.common.db import as_service
from api.models.integrations_core import ExtensionData
from api.models.webshops import WoocommerceConnection
from api.woocommerce.connect import WIPED_COLUMNS
from api.woocommerce.skipped_orders import WOO_EXTENSION_ID
from api.woocommerce.types import SkippedCurrencyOrder


class WooCommerceRepository:
  def __init__(self, session: AsyncSession, company_id: str) -> None:
    self.session = session
    self.company_id = UUID(company_id)

  async def connect_attempts(self, columns: Sequence[str]) -> list[dict[str, Any]]:
    """The company's latest connect attempts, newest first. Empty on a failed read, as the TS read `data` only."""
    c = WoocommerceConnection.__table__.c
    statement = select(*(c[column] for column in columns)).where(c.company_id == self.company_id).order_by(c.created_at.desc()).limit(25)
    return [pg_row(row) for row in (await attempt(self.session, statement)).rows]

  async def skipped_order_values(self, keys: Sequence[str]) -> DbResult:
    """The stored skipped-orders lists of these keys (skipped_orders_key)."""
    c = ExtensionData.__table__.c
    return await attempt(self.session, select(c.key, c.value).where(c.company_id == self.company_id, c.extension_id == WOO_EXTENSION_ID, c.key.in_(keys)))

  async def skipped_orders_row(self, key: str) -> DbResult:
    c = ExtensionData.__table__.c
    return await attempt(self.session, select(c.value, c.updated_at).where(*self._skipped_orders_of(key)))

  async def insert_skipped_orders(self, key: str, user_id: str, orders: Sequence[SkippedCurrencyOrder]) -> DbResult:
    values = {"user_id": UUID(user_id), "company_id": self.company_id, "extension_id": WOO_EXTENSION_ID, "key": key, "value": {"orders": list(orders)}}
    return await attempt(self.session, insert(ExtensionData.__table__).values(values).returning(ExtensionData.__table__.c.id))

  async def replace_skipped_orders(self, key: str, orders: Sequence[SkippedCurrencyOrder], *, read_version: datetime) -> DbResult:
    """Store the list, or remove the row when it is empty, if the row still carries the updated_at that was read. No rows: it moved."""
    table = ExtensionData.__table__
    unmoved = (*self._skipped_orders_of(key), table.c.updated_at == read_version)
    if not orders:
      return await attempt(self.session, delete(table).where(*unmoved).returning(table.c.id))
    return await attempt(self.session, update(table).where(*unmoved).values(value={"orders": list(orders)}).returning(table.c.id))

  def _skipped_orders_of(self, key: str) -> tuple[ColumnElement[bool], ...]:
    c = ExtensionData.__table__.c
    return c.company_id == self.company_id, c.extension_id == WOO_EXTENSION_ID, c.key == key

  async def update_connection(self, connection_id: str, *, only_active: bool = False, **columns: Any) -> None:
    """A refused update is dropped, as the TS read no error off it."""
    c = WoocommerceConnection.__table__.c
    statement = update(WoocommerceConnection.__table__).where(c.id == UUID(connection_id), c.company_id == self.company_id)
    if only_active:
      statement = statement.where(c.status == "active")
    await attempt(self.session, statement.values(columns))

  async def revoke_connection(self, connection_id: str, reason: str) -> None:
    """Flip an active connection to revoked. The store already rejected the keys; keeping decryptable dead ones would be pure data
    retention (same as /disconnect)."""
    await self.update_connection(
      connection_id,
      only_active=True,
      status="revoked",
      error_message=reason,
      consumer_key_encrypted=None,
      consumer_secret_encrypted=None,
      disconnected_at=datetime.now(UTC),
    )

  async def open_connections(self, store_url: str) -> list[dict[str, Any]]:
    """The active and pending connections of one store, their created_at as datetimes. Empty on a failed read."""
    c = WoocommerceConnection.__table__.c
    statement = select(c.id, c.status, c.created_at).where(c.company_id == self.company_id, c.store_url == store_url, c.status.in_(("active", "pending")))
    return (await attempt(self.session, statement)).rows

  async def supersede_pending(self, store_url: str) -> None:
    """A refused update is dropped, as the TS read no error off it."""
    c = WoocommerceConnection.__table__.c
    statement = update(WoocommerceConnection.__table__).where(c.company_id == self.company_id, c.store_url == store_url, c.status == "pending")
    await attempt(self.session, statement.values(dict.fromkeys(WIPED_COLUMNS) | {"status": "error", "error_message": "Superseded by new connection attempt"}))

  async def create_pending(self, *, user_id: str, store_url: str, oauth_state: UUID) -> DbResult:
    table = WoocommerceConnection.__table__
    values = {"company_id": self.company_id, "user_id": UUID(user_id), "store_url": store_url, "status": "pending", "oauth_state": oauth_state}
    return await attempt(self.session, insert(table).values(values).returning(table.c.id))

  async def create_active(self, *, user_id: str, **columns: Any) -> DbResult:
    """A connection whose keys were typed in. Only the server activates one (woocommerce_browser_confirmation_server_only)."""
    table = WoocommerceConnection.__table__
    values = {"company_id": self.company_id, "user_id": UUID(user_id), "status": "active", **columns}
    return await self._as_service(insert(table).values(values).returning(table.c.id, table.c.store_url))

  async def pending_connection(self, connection_id: str) -> DbResult:
    """The row a proof of store control is for, with its staged key."""
    c = WoocommerceConnection.__table__.c
    statement = select(c.id, c.user_id, c.created_at, c.consumer_key_encrypted)
    return await attempt(self.session, statement.where(c.id == UUID(connection_id), c.company_id == self.company_id, c.status == "pending"))

  async def claim_try(self, connection_id: UUID) -> DbResult:
    """Consume the handshake's single-use state: one row for the try that got it, none once it is used."""
    c = WoocommerceConnection.__table__.c
    statement = update(WoocommerceConnection.__table__).where(c.id == connection_id, c.status == "pending", c.oauth_state.is_not(None))
    return await attempt(self.session, statement.values(oauth_state=None).returning(c.id))

  async def confirm_store_control(self, connection_id: UUID) -> DbResult:
    """The confirmation is the server's to write too."""
    c = WoocommerceConnection.__table__.c
    statement = update(WoocommerceConnection.__table__).where(c.id == connection_id, c.status == "pending")
    return await self._as_service(statement.values(browser_confirmed_at=datetime.now(UTC)).returning(c.id))

  async def _as_service(self, statement: Executable) -> DbResult:
    try:
      async with as_service(self.session):
        return DbResult(rows=[dict(row) for row in (await self.session.execute(statement)).mappings()])
    except DBAPIError as error:
      return DbResult(rows=[], error=error)
