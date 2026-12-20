"""The momssats of a static reverse-charge basis account (src/lib/reports/vat-filing-gate.ts).

Stub (PLAN 4.10): reports.api.08 ports the file. Needed by bookkeeping.delta.16 (test_vat_entries.py), whose subject
vat-entries.ts reads it at f55bc8614.
"""

from api.common.port_stub import PortStub


def rc_basis_account_rate(account: str) -> float | None:
  """rcBasisAccountRate: the momssats a static basis account books its basis at (4531 is 25 %), 0.25, 0.12 or 0.06;
  None for any other account."""
  raise PortStub("src/lib/reports/vat-filing-gate.ts:rcBasisAccountRate")
