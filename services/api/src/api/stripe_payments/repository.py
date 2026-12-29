"""The Stripe integration's database access."""

from typing import Any
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.models.invoicing import Invoice
from api.models.webshops import StripeConnection


class StripeRepository:
  def __init__(self, session: AsyncSession, company_id: str) -> None:
    self.session = session
    self.company_id = UUID(company_id)

  async def active_connection(self) -> dict[str, Any] | None:
    """The company's active connection when it holds an account id (at most one: stripe_connections_one_active_per_company).
    None on a failed read, as the TS read `data` only."""
    c = StripeConnection.__table__.c
    result = await attempt(self.session, select(c.id, c.stripe_account_id, c.livemode).where(c.company_id == self.company_id, c.status == "active"))
    connection = pg_row(result.rows[0]) if result.rows else None
    return connection if connection and connection["stripe_account_id"] else None

  async def open_connections(self) -> list[dict[str, Any]]:
    """The active and pending connections, newest first, their created_at as datetimes. Empty on a failed read."""
    c = StripeConnection.__table__.c
    statement = select(c.id, c.status, c.created_at).where(c.company_id == self.company_id, c.status.in_(("active", "pending"))).order_by(c.created_at.desc())
    return (await attempt(self.session, statement)).rows

  async def supersede_pending(self) -> None:
    """A refused update is dropped, as the TS read no error off it."""
    c = StripeConnection.__table__.c
    statement = update(StripeConnection.__table__).where(c.company_id == self.company_id, c.status == "pending")
    await attempt(self.session, statement.values(status="error", error_message="Superseded by new connection attempt", oauth_state=None))

  async def create_pending(self, *, user_id: str, oauth_state: UUID, livemode: bool, return_origin: str) -> DbResult:
    table = StripeConnection.__table__
    values = {
      "company_id": self.company_id,
      "user_id": UUID(user_id),
      "status": "pending",
      "oauth_state": oauth_state,
      "livemode": livemode,
      "return_origin": return_origin,
    }
    return await attempt(self.session, insert(table).values(values).returning(table.c.id))

  async def invoice_payment_link(self, invoice_id: str) -> DbResult:
    c = Invoice.__table__.c
    return await attempt(self.session, select(c.id, c.stripe_payment_link_id).where(c.id == UUID(invoice_id), c.company_id == self.company_id))
