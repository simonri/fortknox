"""Corporate (Bolaget) services. Stubs for the parts other modules need before corporate is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


async def company_identity(ctx: Any) -> Any:
  """src/lib/bolaget/capital/ku31.ts companyIdentity: the company name and org_number for KU31.
  Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/bolaget/capital/ku31.ts:companyIdentity")


async def company_for_pdf(session: Any, company_id: Any) -> Any:
  """src/lib/bolaget/session.ts companyForPdf: the company as a Bolaget document prints it. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/bolaget/session.ts:companyForPdf")
