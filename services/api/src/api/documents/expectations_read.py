"""The reads behind the Inkorg's expectations (src/lib/inkorg/expectations-read.ts, documents.api.06)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_expectations(session: AsyncSession, company_id: Any, today: str) -> list[dict[str, Any]]:
  """loadExpectations: the company's PatternExpectations (api.documents.expectations), read from its own bank rows and
  supplier invoices of the last HISTORY_MONTHS, with the door their documents usually come through. Stub (PLAN 4.10):
  documents.api.06 ports expectations-read.ts with the rest of expectations.ts; needed by documents.api.04 (GET
  /inkorg/expectations)."""
  raise PortStub("src/lib/inkorg/expectations-read.ts:loadExpectations")
