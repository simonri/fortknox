"""The aktiebolag's periodiseringsfonder (src/lib/bokslut/reserves/periodiseringsfond-service.ts)."""

import math
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines
from api.money import js_math_round, round_ore, to_double
from api.tax.ink2.account_mappings import is_account_in_mapping
from api.tax.ink2.balances import amount_of
from api.tax.ink2.periodiseringsfond_cohort import cohort_year_from_account
from api.tax.ink2.periodiseringsfond_uppraekning import PERIODISERINGSFOND_MAPPING

PFOND_AB_RATE = Decimal("0.25")
"""Maximum avsättning for aktiebolag: 25 % of skattemässigt resultat före avsättning. Enskild firma uses 30 % but is handled in
NE/INK1 rather than booked."""
PFOND_AB_RATE_PCT = "25 %"

PFOND_MAX_HOLD_YEARS = 6
"""A fond avsatt år N must be återförd no later than räkenskapsår N+6 (IL 30 kap 7 §)."""

# Schablonintäkt rate on periodiseringsfonder for juridiska personer (IL 30 kap 6a §): statslåneräntan 30 November of the year
# preceding the calendar year in which the beskattningsår ends, floored at 0,5 %. The rate is the SLR itself, not SLR + 1
# procentenhet (that formula is negativ räntefördelning). Keyed by the closing calendar year.
#
# The table starts at closing year 2020. The "100 % of SLR" rule applies to beskattningsår that start 2019-01-01 or later (prop.
# 2017/18:245; before that the rate was 72 % of SLR), so a 2019 closing can still be a brutet räkenskapsår under the old factor:
# 2019 and earlier stay unmapped (fail closed). SLR values per Riksgälden's 30 November announcements.
_SCHABLONINTAKT_RATE_BY_CLOSING_YEAR = {
  2020: Decimal("0.005"),  # SLR 2019-11-30 = -0.09 %, floored to 0.5 %
  2021: Decimal("0.005"),  # SLR 2020-11-30 = -0.10 %, floored to 0.5 %
  2022: Decimal("0.005"),  # SLR 2021-11-30 = 0.23 %, floored to 0.5 %
  2023: Decimal("0.0194"),  # SLR 2022-11-30 = 1.94 %
  2024: Decimal("0.0262"),  # SLR 2023-11-30 = 2.62 %
  2025: Decimal("0.0196"),  # SLR 2024-11-30 = 1.96 %
  2026: Decimal("0.0255"),  # SLR 2025-11-30 = 2.55 %
}


class SchablonintaktRateNotConfiguredError(Exception):
  """The closing year has no SLR in the table. Carries the registry code, so the error envelope answers its Swedish message, and
  the fiscal year so the UI or an agent can name it."""

  code = "SCHABLONINTAKT_RATE_NOT_CONFIGURED"
  name = "SchablonintaktRateNotConfiguredError"

  def __init__(self, fiscal_year: int) -> None:
    super().__init__(
      f"Schablonintäkt rate for fiscal year {fiscal_year} is not configured. "
      + "Add the SLR (30 Nov of the preceding year, floor 0.5 %) to "
      + "SCHABLONINTAKT_RATE_BY_CLOSING_YEAR in periodiseringsfond-service.ts."
    )
    self.fiscal_year = fiscal_year


def get_schablonintakt_rate(fiscal_year: int) -> Decimal:
  """Fails closed for unmapped years: a statutory rate must never be guessed. The table is an annual maintenance item (the SLR is
  published on 30 November); POST callers can override the rate per request while the update lands."""
  rate = _SCHABLONINTAKT_RATE_BY_CLOSING_YEAR.get(fiscal_year)
  if rate is None:
    raise SchablonintaktRateNotConfiguredError(fiscal_year)
  return rate


def resolve_schablonintakt_rate(fiscal_year: int, existing: Sequence[Mapping[str, Any]], override: Decimal | None = None) -> Decimal:
  """The rate for one bokslut run. It only matters when some fond carried a balance at beskattningsårets ingång, so a company
  without fonder never consults the table and never fails on an unmapped year. With opening fonder the table is authoritative
  unless the caller supplied a validated override."""
  if override is not None:
    return override
  if not any(fond["opening_balance"] > 0 for fond in existing):
    return Decimal(0)
  return get_schablonintakt_rate(fiscal_year)


def get_periodiseringsfond_cohort_account(fiscal_year: int) -> str:
  """BAS account convention: '212' + the year's last digit. 2020 is '2120', 2025 is '2125'; 2019 and 2029 share '2129' (BAS 2020)."""
  return f"212{fiscal_year % 10}"


def propose_avsattning(input_: Mapping[str, Any]) -> dict[str, Any] | None:
  """The avsättning, at most 25 % of skattemässigt resultat före avsättning in whole kronor; None when nothing would be set aside
  (a loss year or zero desired).

  `input_`: skattemassigt_resultat_before_avsattning, fiscal_year (the closing year: it picks the cohort account),
  desired_amount (the most when absent) and already_provisioned (this year's cohort account already holds it, so it eats into
  the cap and re-running the flow can never double-provision)."""
  fiscal_year = input_["fiscal_year"]
  base = max(0, math.floor(round_ore(input_["skattemassigt_resultat_before_avsattning"])))
  most = math.floor(base * PFOND_AB_RATE)
  already_provisioned = max(0, math.floor(round_ore(input_.get("already_provisioned") or 0)))
  headroom = max(0, most - already_provisioned)
  asked = input_.get("desired_amount")
  desired = headroom if asked is None else max(0, math.floor(asked))
  amount = min(desired, headroom)
  if amount == 0:
    return None

  cohort_account = get_periodiseringsfond_cohort_account(fiscal_year)
  capped = desired > headroom
  warnings: list[str] = []
  if capped and already_provisioned > 0:
    warnings.append(
      f"Begärt belopp ({desired} kr) översteg kvarvarande utrymme under {PFOND_AB_RATE_PCT}-taket ({most} kr, varav {already_provisioned} kr "
      + f"redan avsatt). Avsättningen begränsades till {headroom} kr."
    )
  elif capped:
    warnings.append(f"Begärt belopp ({desired} kr) översteg {PFOND_AB_RATE_PCT}-taket. Avsättningen begränsades till {most} kr.")

  return {
    "kind": "periodiseringsfond_avsattning",
    "label": f"Avsättning till periodiseringsfond {fiscal_year}",
    "description": f"Debet 8811, kredit {cohort_account}. Max {PFOND_AB_RATE_PCT} av skattemässigt resultat.",
    "amount": amount,
    "lines": [
      {"account_number": "8811", "debit_amount": amount, "credit_amount": 0, "line_description": f"Avsättning periodiseringsfond {fiscal_year}"},
      {"account_number": cohort_account, "debit_amount": 0, "credit_amount": amount, "line_description": f"Periodiseringsfond {fiscal_year}"},
    ],
    "warnings": warnings,
    "computation": {
      "rate": PFOND_AB_RATE,
      "maxAmount": most,
      "desiredAmount": desired,
      "actualAmount": amount,
      "cohortAccount": cohort_account,
      "cohortYear": fiscal_year,
      "cappedToMax": capped,
      "alreadyProvisioned": already_provisioned,
    },
  }


def _is_iso_day(value: str) -> bool:
  """'2025-02-31' passes a shape check but would silently misclassify every entry in the opening/closing split."""
  try:
    return date.fromisoformat(value).isoformat() == value
  except ValueError:
    return False


async def list_existing_periodiseringsfonder(
  session: AsyncSession, company_id: UUID, closing_date: str, period_start: str, opening_balance_entry_id: str | None = None
) -> list[dict[str, Any]]:
  """The company's fonder: every periodiseringsfond account (INK2R 2.29: 211x-213x) with its balance at the closing date and at
  `period_start`, the schablonintäkt base. IL 30 kap 6a § puts every fond held at beskattningsårets ingång in the base, whichever
  of those accounts it is booked on. Each: {account_number, cohort_year (None for an account that names no year, 211x), balance,
  opening_balance, must_return_this_year (cohort year + 6 <= the closing year)}; balances are credit-positive. An account where
  both balances are zero is dropped; a fond fully återförd during the period is kept, so its schablonintäkt survives.

  When the period has an opening-balance entry, that entry already carries the accumulated balances: opening is its lines, closing
  is those plus the period's activity, and earlier entries are ignored (counting them would double every carried fond). Without
  one (a first fiscal year, plain SIE history) the balances are the full history sum, split at period_start."""
  if not closing_date[:4].isdigit():
    raise ValueError(f"Invalid closing date: {closing_date}")
  closing_year = int(closing_date[:4])
  if not _is_iso_day(period_start):
    raise ValueError(f"Invalid period start: {period_start}")

  try:
    lines = await fetch_entry_lines(
      session,
      entry_columns="id, entry_date",
      line_columns="account_number, debit_amount, credit_amount",
      # A reversed entry stays in the ledger and its storno cancels it: counting only 'posted' would see the storno's debit but
      # not the original's credit, a negative phantom balance.
      filter_entries=lambda q: q.eq("company_id", company_id).in_("status", ["posted", "reversed"]).lte("entry_date", closing_date),
      filter_lines=lambda q: q.gte("account_number", "2110").lte("account_number", "2199"),
    )
  except Exception as error:
    raise RuntimeError(f"Failed to fetch periodiseringsfond balances: {error}") from error

  closing: dict[str, Decimal] = {}
  opening: dict[str, Decimal] = {}
  for line in lines:
    account = line["account_number"]
    delta = amount_of(line["credit_amount"]) - amount_of(line["debit_amount"])
    entry_date = str(line["journal_entries"]["entry_date"])
    if opening_balance_entry_id:
      carried = str(line["journal_entry_id"]) == str(opening_balance_entry_id)
      in_closing = carried or entry_date >= period_start
    else:
      carried = entry_date < period_start
      in_closing = True
    closing[account] = closing.get(account, Decimal(0)) + (delta if in_closing else 0)
    opening[account] = opening.get(account, Decimal(0)) + (delta if carried else 0)

  fonder: list[dict[str, Any]] = []
  for account in closing:
    if abs(closing[account]) < Decimal("0.005") and abs(opening[account]) < Decimal("0.005"):
      continue
    if not is_account_in_mapping(account, PERIODISERINGSFOND_MAPPING):
      continue
    cohort_year = cohort_year_from_account(account)
    fonder.append(
      {
        "account_number": account,
        "cohort_year": cohort_year,
        "balance": round_ore(closing[account]),
        "opening_balance": round_ore(opening[account]),
        "must_return_this_year": cohort_year is not None and cohort_year + PFOND_MAX_HOLD_YEARS <= closing_year,
      }
    )
  # Oldest cohort first; fonder without a cohort year last.
  return sorted(fonder, key=lambda fond: (fond["cohort_year"] is None, fond["cohort_year"] or 0, fond["account_number"]))


def propose_ateforing(existing: Sequence[Mapping[str, Any]], input_: Mapping[str, Any]) -> dict[str, Any]:
  """{proposals, schablonintaktAmount}: one proposal per fond returned, in full and `required` when it has reached its 6-year limit,
  otherwise what the caller asks for. `input_`: schablonintakt_rate, and returns (account number to amount; what is left out
  stays unless mandatory).

  The schablonintäkt runs on the opening balance (IL 30 kap 6a §: beskattningsårets ingång), so a fond avsatt in this year's
  bokslut yields none and a fond fully återförd still yields it in full. It is not booked: the bolagsskatt and INK2S 4.6a add it
  to the taxable result."""
  returns = input_.get("returns") or {}
  rate = to_double(input_["schablonintakt_rate"])
  proposals: list[dict[str, Any]] = []
  schablonintakt = 0.0

  for fond in existing:
    account, balance = fond["account_number"], amount_of(fond["balance"])
    name = f"konto {account}" if fond["cohort_year"] is None else str(fond["cohort_year"])
    schablonintakt += max(0.0, to_double(fond["opening_balance"])) * rate

    # Nothing to return. A negative balance is a data anomaly, and a negative återföring could not be booked.
    if balance <= 0:
      continue
    mandatory = fond["must_return_this_year"]
    amount = balance if mandatory else min(Decimal(max(0, math.floor(amount_of(returns.get(account))))), balance)
    if amount <= 0:
      continue

    description = f"Återföring periodiseringsfond {name}"
    proposals.append(
      {
        "kind": "periodiseringsfond_ateforing",
        "label": description,
        "description": f"Debet {account}, kredit 8819.",
        "amount": amount,
        "lines": [
          {"account_number": account, "debit_amount": amount, "credit_amount": 0, "line_description": description},
          {"account_number": "8819", "debit_amount": 0, "credit_amount": amount, "line_description": description},
        ],
        "warnings": [f"Periodiseringsfond {name} har nått 6-årsgränsen och måste återföras."] if mandatory else [],
        "computation": {"cohort_year": fond["cohort_year"], "opening_balance": balance, "return_amount": amount, "was_mandatory": mandatory},
        "required": mandatory,
      }
    )
  return {"proposals": proposals, "schablonintaktAmount": int(js_math_round(schablonintakt))}
