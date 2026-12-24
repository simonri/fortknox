"""Booking-time guard, skattekonto half (port of src/lib/transactions/skattekonto-tax-double.ts, ported early by
banking.delta.11): a bank line booked straight to a tax account when the skattekonto has already booked the same tax.

A payment to Skatteverket is not earmarked (SFL 62 kap. 11 §), so the bank line only ever touches the skattekonto
account and the liabilities are cleared from the skattekontoutdrag. A company that books the skattekonto rows (D 2650 /
K 1630) and then categorises the bank payment as D 2650 / K 1930 clears the moms twice (BFL 5 kap. 1-2 §).

The rule: the booking about to be made puts a tax account against the cash leg and has no line on the skattekonto
account, and a live verifikat of the same calendar month moves that tax account by exactly the same amount on the same
side together with the skattekonto account. Excluded: storno entries and reversed originals, the opening balance, and a
verifikat that another one of the month mirrors exactly on both accounts (an imported annulment pair).

A warning, never a block. Only a door that knows the kontering can ask: it passes `counter_lines`. Silent (None) without
them, without a direct tax line, and on any read error.
"""

import math
import re
from calendar import monthrange
from collections.abc import Collection, Mapping, Sequence
from typing import Any, NamedTuple, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.rows import pg_row
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.format import intl_decimal
from api.money import js_math_round, round_ore_double, to_double
from api.transactions.booking_duplicate import BookedDuplicateCandidate, SkattekontoTaxDoubleFacts, date_ms, detect_booking_duplicate
from api.transactions.skattekonto_tax_accounts import SKATTEKONTO_LEDGER_ACCOUNT_SET, SKATTEKONTO_TAX_ACCOUNTS, same_tax_event_accounts

log = structlog.get_logger("transactions/skattekonto-tax-double")

_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-\d{2}", re.ASCII)


class BookingCounterLine(TypedDict):
  """One line of the kontering about to be booked, ledger sign (debit positive)."""

  account_number: str
  net: float


class SkattekontoTaxTwin(NamedTuple):
  entry: Mapping[str, Any]
  probe: BookingCounterLine
  skattekonto_account: str


def is_skattekonto_tax_double(candidate: Mapping[str, Any] | None) -> bool:
  return candidate is not None and isinstance(candidate.get("skattekonto"), Mapping)


def _ore(value: Any) -> int:
  return int(js_math_round(to_double(value or 0) * 100))


def _sign(value: float) -> int:
  return (value > 0) - (value < 0)


def direct_tax_counter_lines(cash_amount: float, lines: Sequence[BookingCounterLine]) -> list[BookingCounterLine]:
  """The tax lines of a kontering that clear a tax liability straight from the cash leg, netted per account. Empty when
  it has a line on the skattekonto account, for a zero amount, or when no tax line sits on the cash leg's other side (a
  salary payout crediting 2710 withholds tax, it pays none)."""
  cash_sign = _sign(cash_amount)
  if not cash_sign or any(ln["account_number"] in SKATTEKONTO_LEDGER_ACCOUNT_SET for ln in lines):
    return []
  net: dict[str, int] = {}
  for ln in lines:
    if ln["account_number"] in SKATTEKONTO_TAX_ACCOUNTS:
      net[ln["account_number"]] = net.get(ln["account_number"], 0) + _ore(ln["net"])
  return [{"account_number": account, "net": ore / 100} for account, ore in sorted(net.items()) if ore != 0 and _sign(ore) == -cash_sign]


def calendar_month_of(day: str) -> tuple[str, str] | None:
  """First and last day of the calendar month of an ISO date, or None for a malformed date."""
  match = _ISO_DAY.fullmatch(day)
  if not match or not 1 <= int(match[2]) <= 12 or int(match[1]) < 1:
    return None
  return f"{match[1]}-{match[2]}-01", f"{match[1]}-{match[2]}-{monthrange(int(match[1]), int(match[2]))[1]:02d}"


def pick_skattekonto_tax_twin(
  booking_date: str, probes: Sequence[BookingCounterLine], lines: Sequence[Mapping[str, Any]], exclude_entry_ids: Collection[str] = ()
) -> SkattekontoTaxTwin | None:
  """The verifikat among `lines` that already clears one of `probes` through the skattekonto, nearest the booking's date
  first, then lowest id, so a force re-detect returns the candidate the user reviewed."""
  entries: dict[str, Mapping[str, Any]] = {}
  nets: dict[str, dict[str, int]] = {}
  for line in lines:
    e = line["journal_entry"]
    if not e or e["id"] in exclude_entry_ids or e["reverses_id"] or e["source_type"] == "opening_balance":
      continue
    entries.setdefault(e["id"], e)
    net = nets.setdefault(e["id"], {})
    account = line["account_number"]
    net[account] = net.get(account, 0) + _ore(line["debit_amount"]) - _ore(line["credit_amount"])

  via = {
    entry_id: account
    for entry_id, net in nets.items()
    if (account := next((a for a in SKATTEKONTO_LEDGER_ACCOUNT_SET if net.get(a, 0) != 0), None)) is not None
  }

  def net_on_event(entry_id: str, account: str) -> int:
    return sum(nets[entry_id].get(a, 0) for a in same_tax_event_accounts(account))

  found: list[SkattekontoTaxTwin] = []
  for probe in probes:
    ore = _ore(probe["net"])
    for entry_id, account in via.items():
      if net_on_event(entry_id, probe["account_number"]) != ore:
        continue
      moved = nets[entry_id].get(account, 0)
      # An annulment pair: another verifikat of the month undoes this one on both accounts, so neither books the tax.
      annulled = any(other != entry_id and net_on_event(other, probe["account_number"]) == -ore and nets[other].get(account, 0) == -moved for other in via)
      if not annulled:
        found.append(SkattekontoTaxTwin(entries[entry_id], probe, account))
  if not found:
    return None
  target = date_ms(booking_date)
  return min(found, key=lambda f: (abs(date_ms(f.entry["entry_date"]) - target), f.entry["id"], f.probe["account_number"]))


async def detect_skattekonto_tax_double(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """The skattekonto half (see the module docstring): the candidate carries `skattekonto`. None when it does not fire or
  a read fails. `target` is a booking target with `counter_lines`, every line of the verifikat about to be booked."""
  try:
    counter_lines = target.get("counter_lines")
    if not counter_lines:
      return None
    probes = direct_tax_counter_lines(to_double(target["amount"]), counter_lines)
    month = calendar_month_of(str(target["date"]))
    if not probes or not month:
      return None
    first, last = month
    accounts = [*dict.fromkeys(a for p in probes for a in same_tax_event_accounts(p["account_number"])), *SKATTEKONTO_LEDGER_ACCOUNT_SET]

    def in_month(q: EntryLinesQuery) -> EntryLinesQuery:
      return q.eq("company_id", str(company_id)).gte("entry_date", first).lte("entry_date", last).in_("status", ["draft", "posted"])

    lines = await fetch_entry_lines(
      session,
      entry_columns="id, entry_date, description, voucher_series, voucher_number, source_type, reverses_id",
      line_columns="account_number, debit_amount, credit_amount",
      filter_entries=in_month,
      filter_lines=lambda q: q.in_("account_number", accounts),
      attach_entries_as="journal_entry",
    )
    pick = pick_skattekonto_tax_twin(str(target["date"]), probes, lines, set((opts or {}).get("excludeJournalEntryIds") or []))
    if pick is None:
      return None
    facts: SkattekontoTaxDoubleFacts = {"tax_account": pick.probe["account_number"], "skattekonto_account": pick.skattekonto_account}
    return {
      "transaction_id": None,
      "journal_entry_id": pick.entry["id"],
      "voucher_label": format_voucher(pick.entry),
      "entry_date": pick.entry["entry_date"],
      "description": pick.entry["description"],
      "amount": round_ore_double(math.fabs(pick.probe["net"])),
      # No bank leg to link to: the verifikat found books the skattekonto.
      "account_number": None,
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "unverified_reason": None,
      "skattekonto": facts,
    }
  except Exception as err:
    log.warning("skattekonto tax double probe failed: no double-booking warning shown", error=str(err))
    return None


async def is_skattekonto_tax_candidate_for(session: AsyncSession, company_id: UUID | str, booking_date: str, journal_entry_id: str) -> bool:
  """Whether `journal_entry_id` can be a skattekonto candidate for a bank line of `booking_date`: a live verifikat of the
  same calendar month, no storno, with a line on the skattekonto account and one on a tax account. The categorize door
  asks this before its kontering is known, when force names a verifikat the bank-line halves did not detect. False on
  any read error."""
  try:
    month = calendar_month_of(booking_date)
    if not month:
      return False
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT e.entry_date, e.status, e.reverses_id, e.source_type,
                     ARRAY(SELECT l.account_number FROM journal_entry_lines l WHERE l.journal_entry_id = e.id) AS accounts
                FROM journal_entries e WHERE e.company_id = :c AND e.id = CAST(:id AS uuid)
            """),
            {"c": company_id, "id": str(journal_entry_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
    if row is None:
      return False
    entry = pg_row(row)
    if entry["status"] not in ("draft", "posted") or entry["reverses_id"] or entry["source_type"] == "opening_balance":
      return False
    if not month[0] <= entry["entry_date"] <= month[1]:
      return False
    accounts = set(entry["accounts"])
    return not accounts.isdisjoint(SKATTEKONTO_LEDGER_ACCOUNT_SET) and not accounts.isdisjoint(SKATTEKONTO_TAX_ACCOUNTS)
  except Exception as err:
    log.warning("skattekonto tax candidate check failed: treated as no candidate", error=str(err))
    return False


async def detect_kontering_booking_duplicate(
  session: AsyncSession, company_id: UUID | str, target: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> BookedDuplicateCandidate | None:
  """The booking guard's detection for a door that knows its kontering: the bank-line halves first, then the
  skattekonto half. A door without counter lines gets exactly detect_booking_duplicate."""
  return await detect_booking_duplicate(session, company_id, target, opts) or await detect_skattekonto_tax_double(session, company_id, target, opts)


def skattekonto_tax_double_agent_message(candidate: BookedDuplicateCandidate) -> str:
  """The agent doors' refusal text for a skattekonto candidate (Swedish)."""
  facts = candidate["skattekonto"]
  voucher = f"verifikat {candidate['voucher_label']}" if candidate["voucher_label"] else "en befintlig verifikation"
  amount = intl_decimal(abs(candidate["amount"] or 0), locale="sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)
  return (
    f"Möjlig dubbelbokförd skatt: {voucher} ({candidate['entry_date']}) bokför redan {amount} kr på "
    + f"{facts['tax_account']} mot skattekontot ({facts['skattekonto_account']}) samma månad. "
    + f"En betalning till Skatteverket bokförs mot {facts['skattekonto_account']}, inte direkt mot "
    + f"{facts['tax_account']}: bokför transaktionen mot {facts['skattekonto_account']} i stället. "
    + "Kör om med allow_duplicate=true bara om betalningen verkligen avser en annan skatt."
  )
