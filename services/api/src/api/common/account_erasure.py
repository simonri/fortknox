"""Account deletion's guarded entry point: the port of the `anonymize_user_account(target_user_id)` RPC
(db_objects: platform, python_service). The erasure itself stays in SQL as `erase_user_personal_data` (db_objects:
auth, sql_integrity), which this calls after the guards, exactly as the SECURITY DEFINER RPC did.

Accounted never deleted auth.users: the account row stays as a tombstone so BFL-retained bookkeeping keeps its
foreign keys, and `erase_user_personal_data` removes or shreds the personal data. In Fortknox the tombstone is the
`users` row; sessions, MFA factors and identities live in Auth0, which the auth module's deletion route clears.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class AccountErasureError(Exception):
  """One of the RPC's `RAISE EXCEPTION`s: the message and the SQLSTATE the route branches on (P0001: the caller still
  owns an active company, or is not the target; P0002: the account is already deleted)."""

  def __init__(self, message: str, sqlstate: str) -> None:
    super().__init__(message)
    self.sqlstate = sqlstate


async def anonymize_user_account(session: AsyncSession, target_user_id: UUID, *, caller_user_id: UUID | None) -> None:
  """Erase the caller's own account. `caller_user_id` is the RPC's auth.uid(): the signed-in user deleting it.

  Refuses another user's account, a tombstone that is already anonymized, and a user who still owns a company that is
  not archived; then runs `erase_user_personal_data` in the caller's transaction."""
  if caller_user_id != target_user_id:
    # plpgsql's bare RAISE EXCEPTION: SQLSTATE P0001.
    raise AccountErasureError("Can only delete your own account", "P0001")

  # Reject repeat invocations against an already-anonymized tombstone: the account is gone, re-running would only
  # churn the scrubbed row.
  already = (
    await session.execute(
      text("SELECT EXISTS (SELECT 1 FROM profiles WHERE id = :u AND anonymized_at IS NOT NULL)"),
      {"u": target_user_id},
    )
  ).scalar_one()
  if already:
    raise AccountErasureError("Account is already deleted", "P0002")

  blocker_count = (
    await session.execute(
      text("""
        SELECT count(*)
          FROM company_members cm
          JOIN companies c ON c.id = cm.company_id
         WHERE cm.user_id = :u
           AND cm.role = 'owner'
           AND c.archived_at IS NULL
      """),
      {"u": target_user_id},
    )
  ).scalar_one()
  if blocker_count > 0:
    raise AccountErasureError(f"Cannot delete account: user still owns {blocker_count} active compan(y/ies)", "P0001")

  await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": target_user_id})
