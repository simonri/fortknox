"""The origin a bank's redirect return should land on (port of src/lib/bank-feed/request-return.ts, ported early by
banking.api.10)."""

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from api.companies.trusted_origin import request_host, resolve_trusted_app_origin


async def return_origin_for(request: Request, session: AsyncSession) -> str:
  """returnOriginFor: the host the request came to, when it is one Fortknox serves (the canonical app or a registered
  white-label domain), else the canonical origin. No token travels in the return URL, so a brand lookup that fails
  degrades to canonical rather than stopping the signing."""
  return await resolve_trusted_app_origin(request_host(request), on_lookup_failure="canonical", session=session)
