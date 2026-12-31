"""Pending BankID identities (port of src/extensions/general/tic/lib/bankid-pending.ts; security audit 2026-09, account pre-hijacking).

A BankID signup creates the account for whatever address the caller typed. Until that address is proven, the `bankid_identities` row carries
`email_verified_at IS NULL` and the account `app_metadata.bankid_pending: true` instead of `bankid_linked: true`. A pending identity never
signs anyone in, and is never promoted once the account was adopted through another credential. Promotion is core's
(api.auth.callback.reconcile_pending_bankid_identity), and so is the one definition of a foreign credential."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.auth.callback import has_foreign_credential
from api.auth.identity import IdentityError, IdentityUser, identity_provider
from api.common.logger import create_logger
from api.company_lookup.tic.repository import BankIdRepository

log = create_logger("tic/bankid-pending")

__all__ = ["has_foreign_credential", "is_unadopted_pending_account", "revoke_pending_identity"]


def is_unadopted_pending_account(user: IdentityUser) -> bool:
  """Whether the pending account is still what the BankID signup made: address unconfirmed, no foreign credential. Only such an account
  may be deleted outright when the same BankID signs up again: nobody else has a stake in it yet."""
  return not user.email_verified and not has_foreign_credential(user)


async def revoke_pending_identity(session: AsyncSession, user_id: UUID, sub: str, prior_app_metadata: Mapping[str, Any] | None) -> bool:
  """Remove the pending BankID link from an account somebody else now owns: the unverified identity row, and `bankid_pending` in
  app_metadata (best effort). False when the row could not be deleted."""
  deleted = await BankIdRepository(session).delete_pending_identity(user_id)
  if deleted.error is not None:
    log.error("could not revoke pending bankid identity", {"userId": str(user_id), "code": sqlstate(deleted.error), "message": db_message(deleted.error)})
    return False
  try:
    await identity_provider().update_user(sub, app_metadata={**(prior_app_metadata or {}), "bankid_pending": None})
  except Exception as error:
    code = error.code if isinstance(error, IdentityError) else None
    log.error("could not clear bankid_pending after revoking identity", {"userId": str(user_id), "code": code, "message": str(error)})  # noqa: TRY400 (the TS log line)
  return True
