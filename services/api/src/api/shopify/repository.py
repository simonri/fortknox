"""The Shopify integration's database access."""

from typing import Any
from uuid import UUID

from sqlalchemy import insert, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.models.webshops import ShopifyConnection, WebshopOrder


class ShopifyRepository:
  def __init__(self, session: AsyncSession, company_id: str) -> None:
    self.session = session
    self.company_id = UUID(company_id)

  async def active_connection(self, shop_domain: str | None = None) -> dict[str, Any] | None:
    """The company's active connection (at most one: shopify_connections_one_active_per_company), of `shop_domain` when
    given. None on a failed read, as the TS read `data` only."""
    table = ShopifyConnection.__table__
    statement = select(table).where(table.c.company_id == self.company_id, table.c.status == "active")
    if shop_domain is not None:
      statement = statement.where(table.c.shop_domain == shop_domain)
    return await self._maybe_single(statement)

  async def order(self, order_id: str) -> dict[str, Any] | None:
    c = WebshopOrder.__table__.c
    return await self._maybe_single(
      select(c.id, c.platform, c.row_type, c.store_scope, c.platform_order_id).where(c.id == UUID(order_id), c.company_id == self.company_id)
    )

  async def create_connection(self, **columns: Any) -> dict[str, Any]:
    """Insert a connection and answer it. The refused insert raises, its savepoint rolled back."""
    table = ShopifyConnection.__table__
    async with self.session.begin_nested():
      row = (await self.session.execute(insert(table).values(company_id=self.company_id, **columns).returning(table))).mappings().one()
    return pg_row(row)

  async def _maybe_single(self, statement: Any) -> dict[str, Any] | None:
    try:
      async with self.session.begin_nested():
        row = (await self.session.execute(statement)).mappings().one_or_none()
    except DBAPIError:
      return None
    return None if row is None else pg_row(row)
