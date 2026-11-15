"""What follows a change of a user's login address.

`unlink_old_address_identities` is the port of the `unlink_old_address_identities` trigger function (db_objects:
platform, python_service; Accounted fired it on GoTrue's auth.users when the email changed, migration
20260903110000). Fortknox's account lives in Auth0, so whoever completes an email change calls this with the old and
new address: social identities bound to the OLD address are unlinked (whoever owns that mailbox must not keep a
login into the account), `app_metadata.providers` is recomputed, an email identity for the new address is
guaranteed (verified only when the user confirmed the change), and the unlink is written to the auth audit trail
(the structured log, GoTrue's audit_log_entries' counterpart). The email identity itself is never removed.
"""

from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.identity import Identity, identity_provider

audit_log = structlog.get_logger("auth/audit")


async def unlink_old_address_identities(session: AsyncSession, user_id: UUID, old_email: str, new_email: str, *, confirmed: bool) -> None:
  # The trigger fired on `new.email IS DISTINCT FROM old.email`, case-sensitively: a case-only change still unlinks
  # the social identities bound to the (case-insensitively equal) old address.
  if old_email == new_email:
    return
  sub = (await session.execute(text("SELECT auth0_sub FROM users WHERE id = :u"), {"u": user_id})).scalar_one_or_none()
  if sub is None:
    return
  provider = identity_provider()
  user = await provider.get_user(sub)
  if user is None:
    return

  old = old_email.lower()
  # The email (and phone) identity is never removed: the provider moves it itself as part of the change.
  removed = [i for i in user.identities if i.provider not in ("email", "phone") and (i.email or "").lower() == old]
  if not removed:
    return
  for identity in removed:
    await provider.unlink_identity(sub, identity.provider, identity.user_id)

  remaining = [i for i in user.identities if i not in removed]
  if not any(i.provider == "email" for i in remaining):
    # A Google-only account would be left without identities; recovery and a later Google login for the new address
    # link through the email identity. Verified only for a change the user confirmed.
    await provider.add_email_identity(sub, new_email, verified=confirmed)
    remaining.append(Identity(provider="email", user_id=sub, email=new_email, email_verified=confirmed))

  # Recomputed from what is left, so it is right whatever was there.
  metadata = dict(user.app_metadata)
  metadata["providers"] = sorted({i.provider for i in remaining})
  await provider.update_user(sub, app_metadata=metadata)

  audit_log.info(
    "identity_unlink",
    action="identity_unlink",
    actor_id=str(user_id),
    actor_username=old_email,
    log_type="user",
    traits={
      "reason": "email_change",
      "providers": sorted(i.provider for i in removed),
      "old_email": old_email,
      "new_email": new_email,
      "confirmed": confirmed,
    },
  )
