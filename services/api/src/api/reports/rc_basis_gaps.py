"""FK004 per verifikat: reverse-charge output VAT booked (2614/2624/2634) without its basbelopp pair on 44xx/45xx (port of
src/lib/reports/rc-basis-gaps.ts), so the momsdeklaration can list the verifikationer to correct.

read_verifikat_rc_basis and is_rc_basis_gap are the per-verifikat rule. The Korrigera route reads the verifikat again with them at
correction time: the listed row is a snapshot, and a basis the verifikat already reports must not be added twice (crm#1096)."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entries_with_account_lines
from api.bookkeeping.vat_entries import RC_BASIS_BOXES, RC_BASIS_OFFSET_ACCOUNT, is_reverse_charge_basis_account
from api.money import round_ore, to_double
from api.reports.vat_declaration import resolve_period_dates
from api.reports.vat_filing_gate import rc_basis_account_rate
from api.reports.vat_revenue_accounts import fetch_dynamic_vat_accounts

_ZERO = Decimal(0)
RATE_BY_OUTPUT: dict[str, float] = {"2614": 0.25, "2624": 0.12, "2634": 0.06}
RC_BASIS_TOLERANCE = Decimal("0.5")
"""In kronor: fiktiv moms at or below it is ignored, and a momssats is a gap only when its basis falls short by more. The filing
gate's per-rate identity uses the same."""
RC_BASIS_SKIPPED_SOURCE_TYPE = "vat_settlement"
"""The momsredovisning verifikat: it clears 2614/2624/2634 into 2650 and is no purchase, so it has no basis of its own. A period
whose reverse-charge credit notes outweigh its purchases gets 2614 credited by it, which read as fiktiv moms without basis (crm#1766)."""


class RcBasisAtRate(TypedDict):
  """One momssats of a verifikat, as the scan reads it."""

  rcOutputAccount: str
  rate: float
  rcOutputAmount: Decimal  # Net fiktiv moms credited on the output account (ruta 30, 31 or 32).
  expectedBasisAmount: Decimal  # The basis that fiktiv moms implies: moms / sats.
  reportedBasisAmount: Decimal  # Net basis the verifikat reports at this momssats (rc_basis_reading).


class VerifikatRcBasis(TypedDict):
  rates: list[RcBasisAtRate]  # 2614, 2624 and 2634 in that order, zeros included.
  unratedAccounts: list[str]  # Accounts with a non-zero net in the verifikat whose basis is "unrated", sorted.


class RcBasisCountedTwice(TypedDict):
  """A verifikat whose lines declare one reverse-charge purchase twice in rutor 20-24."""

  own_ruta_accounts: list[str]  # Debited accounts that report their own ruta 20-24 and are no BAS basis account, sorted.
  basis_accounts: list[str]  # Debited BAS basis accounts (44xx/45xx), sorted.
  reported_basis_amount: Decimal  # Net basis the lines report in rutor 20-24, every momssats together.
  expected_basis_amount: Decimal  # The basis the lines' fiktiv moms is computed on (moms / sats, summed).


def rc_basis_reading(account: str, accounts: Mapping[str, Any]) -> float | Literal["unrated"] | None:
  """rcBasisReading: the momssats the filing gate buckets a line on `account` at as reverse-charge basis (`accounts` is
  fetch_dynamic_vat_accounts' answer): a configured account's own, else a static BAS basis account's. "unrated" when the account's
  momskod puts it in ruta 20-24 at none of 25, 12 and 6 %: the declaration counts it and nothing pairs it with fiktiv moms, which
  only the kontoplan can fix. None for any other account."""
  if account not in accounts["explicitAccounts"]:
    return rc_basis_account_rate(account)
  rate = accounts["rcBasisRateByAccount"].get(account)
  if rate is not None:
    return rate
  mapping = accounts["mappingByAccount"].get(account)
  return "unrated" if mapping and mapping["box"] in RC_BASIS_BOXES else None


def _debit_net(line: Mapping[str, Any]) -> Decimal:
  return Decimal(str(line["debit_amount"] or 0)) - Decimal(str(line["credit_amount"] or 0))


def read_verifikat_rc_basis(lines: Sequence[Mapping[str, Any]], accounts: Mapping[str, Any]) -> VerifikatRcBasis:
  """readVerifikatRcBasis: one verifikat's fiktiv moms and basis per momssats, from all of its lines."""
  output: dict[str, Decimal] = defaultdict(Decimal)
  basis: dict[float, Decimal] = defaultdict(Decimal)
  unrated: dict[str, Decimal] = defaultdict(Decimal)
  for line in lines:
    account = line["account_number"]
    if account in RATE_BY_OUTPUT:
      output[account] = round_ore(output[account] - _debit_net(line))
      continue
    reading = rc_basis_reading(account, accounts)
    if reading == "unrated":
      unrated[account] = round_ore(unrated[account] + _debit_net(line))
    elif reading is not None:
      basis[reading] = round_ore(basis[reading] + _debit_net(line))
  return {
    "rates": [
      {
        "rcOutputAccount": account,
        "rate": rate,
        "rcOutputAmount": output[account],
        "expectedBasisAmount": round_ore(to_double(output[account]) / rate),
        "reportedBasisAmount": basis[rate],
      }
      for account, rate in RATE_BY_OUTPUT.items()
    ],
    "unratedAccounts": sorted(account for account, net in unrated.items() if net != 0),
  }


def is_rc_basis_gap(rate: RcBasisAtRate) -> bool:
  """isRcBasisGap: fiktiv moms whose basis falls short."""
  return rate["rcOutputAmount"] > RC_BASIS_TOLERANCE and rate["reportedBasisAmount"] + RC_BASIS_TOLERANCE < rate["expectedBasisAmount"]


def missing_rc_basis(rate: RcBasisAtRate) -> Decimal:
  """missingRcBasis: the basis the fiktiv moms implies less the basis reported at its momssats."""
  return round_ore(rate["expectedBasisAmount"] - rate["reportedBasisAmount"])


def rc_basis_counted_twice(lines: Sequence[Mapping[str, Any]], accounts: Mapping[str, Any]) -> RcBasisCountedTwice | None:
  """rcBasisCountedTwice, the mirror of is_rc_basis_gap: the lines report more basis than their fiktiv moms is computed on, because
  a 45xx/4598 pair sits beside a line on an account that reports ruta 20-24 itself. Both put the same base in rutor 20-24 while ruta
  30-32 counts the moms once.

  Only when the lines tell how large the purchase is (fiktiv moms credited: a basis line without it may be a basis-only correction)
  and that a pair is there (4598 credited beside a debited 44xx/45xx), and the basis exceeds both what the fiktiv moms is computed on
  and the pair's own amount. Two purchases in one verifikat, one per way of booking, add up and are not flagged. Summed over the
  momssatser: an account at another sats than the pair still declares the purchase a second time."""
  pair_offset = reported = _ZERO
  reported_by_account: dict[str, Decimal] = defaultdict(Decimal)
  for line in lines:
    account = line["account_number"]
    if account == RC_BASIS_OFFSET_ACCOUNT:
      pair_offset = round_ore(pair_offset - _debit_net(line))
    elif rc_basis_reading(account, accounts) is not None:
      reported = round_ore(reported + _debit_net(line))
      reported_by_account[account] = round_ore(reported_by_account[account] + _debit_net(line))
  if pair_offset <= RC_BASIS_TOLERANCE:
    return None
  rates = read_verifikat_rc_basis(lines, accounts)["rates"]
  expected = round_ore(sum((r["expectedBasisAmount"] for r in rates if r["rcOutputAmount"] > RC_BASIS_TOLERANCE), _ZERO))
  if expected <= 0 or reported <= max(expected, pair_offset) + RC_BASIS_TOLERANCE:
    return None
  debited = sorted(account for account, net in reported_by_account.items() if net > 0)
  basis_accounts = [account for account in debited if is_reverse_charge_basis_account(account)]
  if not basis_accounts:
    return None
  return {
    "own_ruta_accounts": [account for account in debited if account not in basis_accounts],
    "basis_accounts": basis_accounts,
    "reported_basis_amount": reported,
    "expected_basis_amount": expected,
  }


async def find_rc_basis_gaps(
  session: AsyncSession, company_id: UUID | str, period_type: str, year: int, period: int, *, fiscal_period_id: str | None = None
) -> list[dict[str, Any]]:
  """findRcBasisGaps: the period's posted verifikat whose fiktiv moms lacks basis, the momsredovisning left out, by voucher series and
  number: {entryId, voucherNumber, voucherSeries, entryDate, description, rcOutputAccount, rcOutputAmount, expectedBasisAmount,
  missingBasisAmount, rate}. One row per momssats that falls short: a basis at one sats never covers moms at another. The period is the
  declaration's own (helårsmoms covers the räkenskapsår)."""
  dates = await resolve_period_dates(session, company_id, period_type, year, period, fiscal_period_id)
  accounts = await fetch_dynamic_vat_accounts(session, company_id)
  entries = await fetch_entries_with_account_lines(
    session,
    UUID(str(company_id)),
    start=date.fromisoformat(dates["start"]),
    end=date.fromisoformat(dates["end"]),
    accounts=list(RATE_BY_OUTPUT),
    statuses=["posted"],
    all_lines=True,
  )
  gaps = [
    {
      "entryId": entry["id"],
      "voucherNumber": entry["voucher_number"],
      "voucherSeries": entry["voucher_series"],
      "entryDate": entry["entry_date"],
      "description": entry["description"],
      "rcOutputAccount": rate["rcOutputAccount"],
      "rcOutputAmount": rate["rcOutputAmount"],
      "expectedBasisAmount": rate["expectedBasisAmount"],
      "missingBasisAmount": missing_rc_basis(rate),
      "rate": rate["rate"],
    }
    for entry in entries
    if entry["source_type"] != RC_BASIS_SKIPPED_SOURCE_TYPE
    for rate in read_verifikat_rc_basis(entry["lines"], accounts)["rates"]
    if is_rc_basis_gap(rate)
  ]

  def series_then_number(gap: Mapping[str, Any]) -> tuple[str, str, int]:
    # localeCompare: letters first, lower case before upper on a tie.
    series = gap["voucherSeries"] or ""
    return series.casefold(), series.swapcase(), gap["voucherNumber"]

  return sorted(gaps, key=series_then_number)
