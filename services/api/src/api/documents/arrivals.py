"""How documents came in (src/lib/intake/arrivals.ts, documents.api.07)."""

from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def list_arrivals_for_outputs(session: AsyncSession, company_id: Any, outputs: Sequence[dict[str, str]]) -> list[dict[str, Any]]:
  """listArrivalsForOutputs: the arrivals (with their outputs) that produced any of `outputs` (`{kind, id}` each),
  oldest first, read for the company. Stub (PLAN 4.10): documents.api.07 ports arrivals.ts; needed by documents.api.04
  (GET /documents/{id}/arrivals)."""
  raise PortStub("src/lib/intake/arrivals.ts:listArrivalsForOutputs")


async def summarise_arrivals(arrivals: Sequence[dict[str, Any]], *, to_request: Callable[[str], dict[str, Any]] | None = None) -> list[dict[str, Any]]:
  """summariseArrivals: each arrival as the Inkorg shows it (ArrivalSummary), its original signed for
  ARRIVAL_ORIGINAL_URL_TTL_SEC from the company's own storage only. The TS took the service-role storage client; here
  the documents bucket is the server's own. `to_request` (ArrivalOriginalRequest) turns the signed URL into the request a
  client makes for the original; the raw signed URL without it. Stub (PLAN 4.10): documents.api.07; needed by documents.api.04."""
  raise PortStub("src/lib/intake/arrivals.ts:summariseArrivals")
