"""The WooCommerce integration's database access for its extension routes (extension.py)."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Executable, insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.common.db import as_service
from api.models.integrations_core import ExtensionData
from api.models.webshops import WoocommerceConnection
from api.woocommerce.connect import WIPED_COLUMNS
from api.woocommerce.skipped_orders import WOO_EXTENSION_ID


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
