"""The company's latest provider connect that never got a token (port of src/lib/providers/unfinished-connect.ts,
ported early by import_export.api.02).

No table of its own: the consent row is the record of the attempt. POST /connect writes a status-0 row when the connect
step opens and deletes the provider's older token-less ones, so the newest status-0 row is the latest attempt.
"""

from datetime import UTC, datetime, timedelta
from typing import Final, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_value
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL

UNFINISHED_CONNECT_MIN_AGE: Final = timedelta(minutes=30)
"""A connect attempt younger than this may still be in progress."""


class UnfinishedConnect(TypedDict):
  provider: str
  startedAt: str


async def find_unfinished_connect(session: AsyncSession, company_id: str, now: datetime | None = None) -> UnfinishedConnect | None:
  """The newest status-0 attempt, when it is older than UNFINISHED_CONNECT_MIN_AGE, has no token, and the customer has
  not moved on since: no accepted connection to the same provider, none started after it, and no completed SIE import
  created after it. A failed query answers None: a wrong prompt tells a connected customer their connection failed."""
  found = await attempt(
    session,
    "SELECT id, provider, created_at FROM provider_consents WHERE company_id = CAST(:c AS uuid) AND status = 0 ORDER BY created_at DESC LIMIT 1",
    {"c": company_id},
  )
  row = found.first
  if row is None or (now or datetime.now(UTC)) - row["created_at"] < UNFINISHED_CONNECT_MIN_AGE:
    return None
  moved_on = await attempt(
    session,
    f"""SELECT EXISTS (SELECT 1 FROM provider_consent_tokens WHERE consent_id = :id)
            OR EXISTS (SELECT 1 FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL} AND created_at > :started)
            OR EXISTS (SELECT 1 FROM provider_consents WHERE company_id = CAST(:c AS uuid) AND status = 1
                          AND (provider = :provider OR created_at > :started)) AS moved_on""",
    {"id": row["id"], "c": company_id, "started": row["created_at"], "provider": row["provider"]},
  )
  if moved_on.first is None or moved_on.first["moved_on"]:
    return None
  return {"provider": row["provider"], "startedAt": pg_value(row["created_at"])}
