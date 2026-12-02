"""Personal details out of events past 30 days. Stub for the platform port of the remove_event_personal_details RPC
(db_objects: platform, python_service; PLAN 4.10)."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def remove_event_personal_details(session: AsyncSession, *, p_limit: int) -> int:
  """The `remove_event_personal_details` RPC: for at most p_limit rows of event_log and of event_outbox each whose
  event is past 30 days and still has its personal details, set personal_details_removed_at (the append-only trigger
  replaces the payload with event_data_without_personal_details); answers the rows changed, 0 when none is left."""
  raise PortStub("function:remove_event_personal_details")
