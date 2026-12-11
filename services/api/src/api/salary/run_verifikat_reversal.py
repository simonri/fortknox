"""A booked salary run's verifikat, reversed on its own (src/lib/salary/run-verifikat-reversal.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); salary.api.12 ports them.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def assert_salary_run_verifikat_reversible(session: Any, company_id: Any, entry: Mapping[str, Any]) -> None:
  raise PortStub("src/lib/salary/run-verifikat-reversal.ts:assertSalaryRunVerifikatReversible")


async def assert_corrected_salary_run_verifikat_reversible(session: Any, company_id: Any, corrected_original: Mapping[str, Any]) -> None:
  raise PortStub("src/lib/salary/run-verifikat-reversal.ts:assertCorrectedSalaryRunVerifikatReversible")
