"""The momsdeklaration's filing verdict (src/lib/reports/vat-close-check.ts).

Stub (PLAN 4.10): reports ports the file. Needed by vat.api.02 (api.vat.check_review_service).
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def vat_filing_verdict(
  session: AsyncSession,
  company_id: UUID | str,
  declaration: Mapping[str, Any],
  *,
  fiscal_period_id: UUID | str | None = None,
  kontantmetod_cutoff: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """vatFilingVerdict: `{checks, blocked, gaps}`: the declaration's findings as the filing gate reads them, whether an
  ERROR blocks the filing, and the per-verifikat basis gaps (None when the scan failed). `kontantmetod_cutoff` is
  fetch_kontantmetod_cutoff_vat_facts' answer."""
  raise PortStub("src/lib/reports/vat-close-check.ts:vatFilingVerdict")
