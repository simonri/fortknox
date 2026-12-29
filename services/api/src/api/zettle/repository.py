"""The Zettle integration's database access."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.models.webshops import ZettleConnection


class ZettleRepository:
  def __init__(self, session: AsyncSession, company_id: str) -> None:
    self.session = session
    self.company_id = UUID(company_id)

  async def has_active_connection(self) -> bool:
    """False on a failed read, as the TS read `data` only."""
    c = ZettleConnection.__table__.c
    return bool((await attempt(self.session, select(c.id).where(c.company_id == self.company_id, c.status == "active"))).rows)

  async def supersede_pending(self) -> None:
    """A refused update is dropped, as the TS read no error off it."""
    c = ZettleConnection.__table__.c
    statement = update(ZettleConnection.__table__).where(c.company_id == self.company_id, c.status == "pending")
    await attempt(self.session, statement.values(status="error", oauth_state=None, error_message="Ersatt av ny anslutning"))

  async def create_pending(self, *, user_id: str, oauth_state: str, return_origin: str) -> DbResult:
    table = ZettleConnection.__table__
    values = {"company_id": self.company_id, "user_id": UUID(user_id), "status": "pending", "oauth_state": oauth_state, "return_origin": return_origin}
    return await attempt(self.session, insert(table).values(values).returning(table.c.id))

  async def claim_sync(self, connection_id: str, *, now: datetime, until: datetime) -> DbResult:
    """Take the active connection's sync claim until `until`: no rows while another run holds it."""
    c = ZettleConnection.__table__.c
    statement = update(ZettleConnection.__table__).where(
      c.id == UUID(connection_id), c.company_id == self.company_id, c.status == "active", c.sync_lock_until < now
    )
    return await attempt(self.session, statement.values(sync_lock_until=until).returning(c.id))

  async def update_connection(self, connection_id: str, *, only_active: bool = False, **columns: Any) -> DbResult:
    c = ZettleConnection.__table__.c
    statement = update(ZettleConnection.__table__).where(c.id == UUID(connection_id), c.company_id == self.company_id)
    if only_active:
      statement = statement.where(c.status == "active")
    return await attempt(self.session, statement.values(columns))

  async def revoke_connection(self, connection_id: str, reason: str) -> None:
    """Flip an active connection to revoked, its dead refresh token wiped. A refused update is dropped, as the TS read no error off it."""
    await self.update_connection(
      connection_id,
      only_active=True,
      status="revoked",
      error_message=reason,
      refresh_token_encrypted=None,
      oauth_state=None,
      disconnected_at=datetime.now(UTC),
    )
