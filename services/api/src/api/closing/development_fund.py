"""The fond för utvecklingsutgifter (src/lib/bokslut/development-fund.ts).

Stub (PLAN 4.10): closing.api.11 ports the file."""

from typing import Any

from api.common.port_stub import PortStub


async def build_development_fund_proposal(session: Any, company_id: Any, fiscal_period_id: str, form: Any) -> dict[str, Any] | None:
  """Fond för utvecklingsutgifter (K3): `{proposal, ...}` or None."""
  raise PortStub("src/lib/bokslut/development-fund.ts:buildDevelopmentFundProposal")
