"""The avsättningsår a periodiseringsfond account names. Port of src/lib/reports/ink2/periodiseringsfond-cohort.ts, ported
early by tax.api.01."""

import re


def cohort_year_from_account(account_number: str) -> int | None:
  """From the BAS convention: 2120-2128 are the fonder of 2020-2028, 2129 the fond of 2019 (BAS 2020), and 2130-2139 their
  "nr 2" twins (2130 "Periodiseringsfond 2020: nr 2"). None for an account that names no year, e.g. 2110
  periodiseringsfonder in general. Read by the bokslut's fond register and by the INK2 uppräkning (4.6d)."""
  if not re.fullmatch(r"21[23][0-9]", account_number):
    return None
  last_digit = int(account_number[-1])
  # As fiscal years extend past 2029 the convention will recycle (2120 might mean 2030 then); capped at the 2020s.
  return 2019 if last_digit == 9 else 2020 + last_digit
