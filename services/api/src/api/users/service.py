from uuid import UUID

import structlog
from sqlalchemy import text

from api.common.db.postgres import AsyncSession
from api.common.repository.get_or_create import get_or_create
from api.mail import service as mail_service
from api.models.user import User
from api.notifications import service as notifications_service
from api.users.repository import UserRepository

log = structlog.get_logger()


class UserService:
  async def is_anonymized(self, session: AsyncSession, user_id: UUID) -> bool:
    """Whether the account was erased (profiles.anonymized_at set by erase_user_personal_data)."""
    return bool(
      (await session.execute(text("SELECT EXISTS (SELECT 1 FROM profiles WHERE id = :u AND anonymized_at IS NOT NULL)"), {"u": user_id})).scalar_one()
    )

  async def is_anonymized_sub(self, session: AsyncSession, auth0_sub: str) -> bool:
    """Whether the account behind an Auth0 sub was erased (False while it has no account yet)."""
    return bool(
      (
        await session.execute(
          text("SELECT EXISTS (SELECT 1 FROM users u JOIN profiles p ON p.id = u.id WHERE u.auth0_sub = :s AND p.anonymized_at IS NOT NULL)"),
          {"s": auth0_sub},
        )
      ).scalar_one()
    )

  async def get_or_create_by_sub(
    self,
    session: AsyncSession,
    auth0_sub: str,
    email: str | None,
    *,
    email_verified: bool | None = None,
  ) -> User:
    """The account behind an Auth0 sub, created on first sight. `email_verified` is Auth0's verified flag from the
    token (None when the token does not carry it): users.email_verified mirrors it, as GoTrue's email_confirmed_at was
    set for every confirmed account, and the kept join_byra_* functions read it."""
    repo = UserRepository.from_session(session)

    async def on_found(user: User) -> User:
      # Keep email and its verified flag in sync with Auth0, except on an erased account: a token minted before the
      # erasure must never write the erased address back into the tombstone.
      changes: dict[str, object] = {}
      if email and user.email != email:
        changes["email"] = email
      if email_verified is not None and user.email_verified != email_verified:
        changes["email_verified"] = email_verified
      if changes and not await self.is_anonymized(session, user.id):
        await repo.update(user, update_dict=changes, flush=True)
        if "email" in changes:
          await mail_service.sync_profile_email(session, user.id, email)
        # Only an address this token vouches for: without the claim users.email_verified still speaks of the old one.
        if email_verified and user.email:
          await notifications_service.join_byra_teams_on_confirmed_email(session, user.id)
      return user

    user, created = await get_or_create(
      session,
      fetch=lambda: repo.get_by_sub(auth0_sub),
      on_found=on_found,
      build=lambda: User(auth0_sub=auth0_sub, email=email, email_verified=bool(email_verified)),
      create=lambda new_user: repo.create(new_user, flush=True),
    )

    if created:
      # handle_new_user (db_objects: auth, python_service; Accounted's trigger on auth.users): every account has a
      # profiles row, seeded with the address. full_name comes from POST /user/profile.
      await session.execute(
        text("INSERT INTO profiles (id, email, full_name) VALUES (:id, :email, NULL) ON CONFLICT (id) DO NOTHING"),
        {"id": user.id, "email": email},
      )
      if email_verified and email:
        await notifications_service.join_byra_teams_on_confirmed_email(session, user.id)
      log.info("Created new user", user_id=str(user.id))
    return user


user_service = UserService()
