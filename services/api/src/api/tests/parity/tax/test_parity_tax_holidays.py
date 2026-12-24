"""Tax's holiday calendar (src/lib/tax/swedish-holidays.ts isSwedishHolidayISO), ported ahead by banking.delta.09, against
the answers the TS recorded for salary's premium engine."""

from collections.abc import Callable

from api.tax.service import is_swedish_holiday_iso
from api.tests.parity.conftest import ParityFixture


def test_is_swedish_holiday_iso(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  assert_parity(is_swedish_holiday_iso, parity_fixture("salary/is_swedish_holiday_iso.expected.json.gz"))
