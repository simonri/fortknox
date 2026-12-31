"""The BankID routes' database access: bankid_identities, bankid_enrichment, bankid_consumed_sessions and the account behind a signup."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import DbResult, attempt
from api.models.auth import BankidConsumedSession, BankidEnrichment, BankidIdentity, Profile
from api.models.user import User


class BankIdRepository:
  def __init__(self, session: AsyncSession) -> None:
    self.session = session

  async def identity_by_hash(self, personal_number_hash: str) -> DbResult:
    c = BankidIdentity.__table__.c
    return await attempt(self.session, select(c.user_id, c.email_verified_at).where(c.personal_number_hash == personal_number_hash))

  async def identity_of(self, user_id: UUID) -> dict[str, Any] | None:
    c = BankidIdentity.__table__.c
    return (await attempt(self.session, select(c.user_id, c.email_verified_at).where(c.user_id == user_id))).first

  async def insert_identity(
    self,
    *,
    user_id: UUID,
    personal_number_hash: str,
    personal_number_enc: bytes,
    given_name: str | None,
    surname: str | None,
    email_verified_at: datetime | None,
  ) -> DbResult:
    return await attempt(
      self.session,
      insert(BankidIdentity).values(
        user_id=user_id,
        personal_number_hash=personal_number_hash,
        personal_number_enc=personal_number_enc,
        given_name=given_name,
        surname=surname,
        email_verified_at=email_verified_at,
      ),
    )

  async def delete_identity(self, user_id: UUID) -> DbResult:
    return await attempt(self.session, delete(BankidIdentity).where(BankidIdentity.user_id == user_id))

  async def delete_pending_identity(self, user_id: UUID) -> DbResult:
    return await attempt(self.session, delete(BankidIdentity).where(BankidIdentity.user_id == user_id, BankidIdentity.email_verified_at.is_(None)))

  async def claim_session(self, session_id: str) -> DbResult:
    """The primary key is the claim: 23505 when another request spent the session first."""
    return await attempt(self.session, insert(BankidConsumedSession).values(session_id=session_id))

  async def upsert_enrichment(self, user_id: UUID, company_roles: list[Any], enriched_at: datetime | None) -> DbResult:
    row = {"company_roles": company_roles, "enriched_at_utc": enriched_at}
    return await attempt(
      self.session, pg_insert(BankidEnrichment).values(user_id=user_id, **row).on_conflict_do_update(index_elements=[BankidEnrichment.user_id], set_=row)
    )

  async def company_roles(self, user_id: UUID) -> Any:
    return (await self.session.execute(select(BankidEnrichment.company_roles).where(BankidEnrichment.user_id == user_id))).scalar_one_or_none()

  async def sub_of(self, user_id: UUID) -> str:
    return (await self.session.execute(select(User.auth0_sub).where(User.id == user_id))).scalar_one()

  async def set_full_name(self, user_id: UUID, full_name: str | None) -> None:
    await self.session.execute(update(Profile).where(Profile.id == user_id).values(full_name=full_name))

  async def delete_account(self, user_id: UUID) -> None:
    """The users row and what cascades from it (the profile, the BankID identity)."""
    await self.session.execute(delete(User).where(User.id == user_id))
