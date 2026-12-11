"""The accounts a körjournal period is booked against (lib/mileage/counter-accounts.ts, purchasing.api.08).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv). api.expenses.mileage_service still carries the previous pin's three accounts until
purchasing's delta of mileage-service.ts imports these.
"""

from typing import Literal, get_args

type MileageCounterAccount = Literal["2820", "2893", "2018", "1930"]
MILEAGE_COUNTER_ACCOUNTS: tuple[MileageCounterAccount, ...] = get_args(MileageCounterAccount.__value__)
