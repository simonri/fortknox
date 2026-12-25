"""The arbetsgivaravgifter age tier from the personnummer and the year the pay is made (port of
src/lib/salary/avgift-tier.ts, ported early by salary.delta.06): the one rule the salary engine and the vacation year
close (the 2940 target) share.

- born 1937 or earlier: no avgifter
- `reduced_age` at årets ingång: only the ålderspensionsavgift (67 from payment year 2026, SAL 2 kap; in payroll config)
- everyone else: the standard tier. The temporary youth rate (Lag 2026:100) also depends on the payment month and caps
  the basis, so the engine applies it after this tier says standard.
"""

import re
from typing import Literal

from api.salary.personnummer import calculate_age_at_year_start

type AvgiftAgeTier = Literal["exempt", "reduced", "standard"]


def avgift_age_tier(personnummer: str, year: int, reduced_age: float) -> AvgiftAgeTier:
  """`personnummer` is the 12-digit plaintext; a malformed one reads as standard."""
  birth_year = re.match(r"\s*([+-]?\d+)", personnummer[:4])
  if birth_year is None:
    return "standard"
  if int(birth_year.group(1)) <= 1937:
    return "exempt"
  return "reduced" if calculate_age_at_year_start(personnummer, year) >= reduced_age else "standard"
