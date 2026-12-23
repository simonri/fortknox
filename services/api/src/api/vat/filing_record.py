"""The recorded momsdeklaration filing (src/lib/vat/filing-record.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.11 (fiscal-year-law-doors' VAT filing case); vat.api.01 ports it.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def vat_filing_date_problem(filing: Mapping[str, Any], today_iso: str, fiscal_year_end_month: int) -> str | None:
  """The registry code refusing a filing date (VAT_FILING_PERIOD_NOT_ENDED while the period has not ended), or None."""
  raise PortStub("src/lib/vat/filing-record.ts:vatFilingDateProblem")
