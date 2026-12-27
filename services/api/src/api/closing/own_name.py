"""The `updated_by = auth.uid()` half of a table's insert and update policies: a member writes in their own name only."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import current_db_context
from api.parties.rpc import RpcError


def require_own_name(session: AsyncSession, user_id: UUID, table: str) -> None:
  """Refuses a `user_id` other than the session's acting user. A session without one is a trusted server path."""
  context = current_db_context(session)
  if context is not None and context.user_id is not None and context.user_id != user_id:
    raise RpcError(f'new row violates row-level security policy for table "{table}"', "42501")
