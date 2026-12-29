"""The Zettle integration's database access."""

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
