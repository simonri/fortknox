"""Is a Skatteverket event already in the ledger WITHOUT the skattekonto (extensions/general/skatteverket/lib/skattekonto-direct.ts, PH 171)?

The other guards read the skattekonto account. Some books never touch it: a previous system that paid the tax straight from the bank to
the tax accounts, or a bank line categorised as 1930 against 2510. Booking those rows would record every liability and payment twice.

Booking a row is one line on the skattekonto account and one counter line. The event is already in the ledger when a live verifikat of
the event's calendar month moves the counter account by exactly the same amount on the same side, is a payment (it moves a bank account
and an account outside it, so an accrual never counts), has no line on the skattekonto account, and is no storno, no half of an annulment
pair, no opening balance and linked to no row. The month matters: a fixed monthly F-skatt must not reach its neighbour's verifikat."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines, fetch_lines_by_entry_ids
from api.common.dates import add_days_iso, days_between_iso
from api.common.skatteverket_types import SkattekontoLedgerTwin
from api.reconciliation import db
from api.reconciliation.db import num
from api.reconciliation.skattekonto_ledger_plan import to_ore
from api.skatteverket.skattekonto_cancelled_entries import CANCELLATION_LOOKAROUND_DAYS, find_cancelled_entry_ids
from api.skatteverket.skattekonto_link import error_text
from api.transactions.skattekonto_tax_accounts import same_tax_event_accounts

LIVE_ENTRY_STATUSES = ["draft", "posted"]


@dataclass(frozen=True, slots=True)
class CounterLine:
  """The line of a row's booking that is not on the skattekonto account; `net` in ledger sign, debit positive."""

  account: str
  net: Decimal

  def same_as(self, other: "CounterLine") -> bool:
    return self.account == other.account and to_ore(self.net) == to_ore(other.net)


@dataclass(frozen=True, slots=True)
class DirectProbe:
  id: str
  transaktionsdatum: str
  counter: CounterLine

  @property
  def month(self) -> str:
    return self.transaktionsdatum[:7]


def is_cash_account(account: str) -> bool:
  """BAS class 19, Kassa och bank."""
  return account.startswith("19")


def _read_window(first_month: str, last_month: str) -> tuple[str, str]:
  """The months with the annulment lookaround: the other half of an imported pair may lie outside them."""
  year, month = map(int, last_month.split("-"))
  next_month = f"{year + 1}-01-01" if month == 12 else f"{year}-{month + 1:02d}-01"
  return add_days_iso(f"{first_month}-01", -CANCELLATION_LOOKAROUND_DAYS), add_days_iso(next_month, CANCELLATION_LOOKAROUND_DAYS - 1)


def _line_net(line: Mapping[str, Any]) -> int:
  return to_ore(num(line["debit_amount"])) - to_ore(num(line["credit_amount"]))


def _net_on(entry: Mapping[str, Any], account: str) -> int:
  """The entry's net on the account and every account that holds the same event (2510 and 2518 for F-skatt)."""
  accounts = same_tax_event_accounts(account)
  return sum(_line_net(line) for line in entry["lines"] if line["account_number"] in accounts)


def _may_hold(entry: Mapping[str, Any], account: str) -> bool:
  if entry["status"] not in LIVE_ENTRY_STATUSES or entry.get("reverses_id") or entry.get("reversed_by_id") or entry.get("source_type") == "opening_balance":
    return False
  if any(line["account_number"] == account for line in entry["lines"]):
    return False
  moved = [is_cash_account(line["account_number"]) for line in entry["lines"] if _line_net(line)]
  return any(moved) and not all(moved)


def ledger_twin(entry: Mapping[str, Any]) -> SkattekontoLedgerTwin:
  """The verifikat as a refusal names it."""
  return {
    "journal_entry_id": entry["id"],
    "voucher_series": entry.get("voucher_series"),
    "voucher_number": entry.get("voucher_number"),
    "entry_date": entry["entry_date"],
    "description": entry.get("description") or "",
    "status": entry["status"],
  }


def select_direct_holders(
  probes: Sequence[DirectProbe], entries: Sequence[dict[str, Any]], linked_entry_ids: set[str], account: str
) -> dict[str, list[SkattekontoLedgerTwin]]:
  """For each probe, the verifikat that already hold its event, nearest date first. Pure. `entries` carry all their lines and include
  every verifikat that could be the other half of an annulment pair."""
  out: dict[str, list[SkattekontoLedgerTwin]] = {probe.id: [] for probe in probes}
  never = find_cancelled_entry_ids(entries) | linked_entry_ids
  eligible = [entry for entry in entries if entry["id"] not in never and _may_hold(entry, account)]
  for probe in probes:
    want = to_ore(probe.counter.net)
    if want == 0 or probe.counter.account == account:
      continue
    holders = [entry for entry in eligible if entry["entry_date"][:7] == probe.month and _net_on(entry, probe.counter.account) == want]
    holders.sort(key=lambda entry: (abs(days_between_iso(probe.transaktionsdatum, entry["entry_date"])), entry.get("voucher_number") or 0))
    out[probe.id] = [ledger_twin(entry) for entry in holders]
  return out


def _cluster_by_month(probes: Sequence[DirectProbe]) -> list[list[DirectProbe]]:
  """Months whose read windows overlap share one read."""
  clusters: list[list[DirectProbe]] = []
  reach = ""
  for probe in sorted(probes, key=lambda probe: probe.transaktionsdatum):
    from_, to = _read_window(probe.month, probe.month)
    if not clusters or from_ > reach:
      clusters.append([])
    clusters[-1].append(probe)
    reach = max(reach, to)
  return clusters


def _search_failed(err: Exception) -> RuntimeError:
  return RuntimeError(f"Kunde inte kontrollera om händelsen redan finns i bokföringen: {error_text(err)}. Försök igen.")


async def _search_cluster(session: AsyncSession, company_id: UUID | str, probes: Sequence[DirectProbe], account: str) -> dict[str, list[SkattekontoLedgerTwin]]:
  from_, to = _read_window(min(probe.month for probe in probes), max(probe.month for probe in probes))
  amounts: dict[str, set[int]] = {}
  for probe in probes:
    for counter_account in same_tax_event_accounts(probe.counter.account):
      amounts.setdefault(counter_account, set()).add(abs(to_ore(probe.counter.net)))
  lines = await fetch_entry_lines(
    session,
    entry_columns="id, entry_date, status, voucher_series, voucher_number, description, source_type, reverses_id, reversed_by_id",
    line_columns="account_number, debit_amount, credit_amount",
    filter_entries=lambda q: q.eq("company_id", company_id).gte("entry_date", from_).lte("entry_date", to).in_("status", LIVE_ENTRY_STATUSES),
    filter_lines=lambda q: q.in_("account_number", list(amounts)),
  )
  # Either side: a mirror, the other half of an annulment, carries the amount on the opposite one.
  heads = {
    line["journal_entries"]["id"]: {**line["journal_entries"], "lines": []}
    for line in lines
    if amounts[line["account_number"]] & {to_ore(num(line["debit_amount"])), to_ore(num(line["credit_amount"]))}
  }
  if not heads:
    return {probe.id: [] for probe in probes}
  for line in await fetch_lines_by_entry_ids(session, list(heads), "account_number, debit_amount, credit_amount"):
    heads[line["journal_entry_id"]]["lines"].append(line)
  linked = await db.rows(
    session,
    """
    SELECT DISTINCT journal_entry_id FROM skattekonto_transactions
     WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
    """,
    {"c": str(company_id), "ids": list(heads)},
  )
  return select_direct_holders(probes, list(heads.values()), {row["journal_entry_id"] for row in linked}, account)


async def find_direct_ledger_holders(
  session: AsyncSession, company_id: UUID | str, probes: Sequence[DirectProbe], account: str
) -> dict[str, list[SkattekontoLedgerTwin]]:
  """select_direct_holders over the ledger; every probe gets an entry. Raises when a read fails: no answer is safe without it."""
  out: dict[str, list[SkattekontoLedgerTwin]] = {probe.id: [] for probe in probes}
  usable = [probe for probe in probes if to_ore(probe.counter.net) and probe.counter.account != account]
  try:
    async with session.begin_nested():
      for cluster in _cluster_by_month(usable):
        out.update(await _search_cluster(session, company_id, cluster, account))
  except Exception as err:
    raise _search_failed(err) from err
  return out


@dataclass(frozen=True, slots=True)
class DirectHolders:
  counter: CounterLine
  holders: list[SkattekontoLedgerTwin]


async def find_direct_ledger_holders_for_ids(
  session: AsyncSession, company_id: UUID | str, ids: Sequence[str], account: str, counter_of: Callable[[dict[str, Any]], Awaitable[CounterLine | None]]
) -> dict[str, DirectHolders]:
  """The same for the open rows among `ids`, each with the counter line `counter_of` says its booking would carry. A row without one (no
  rule) is left out: the booking answers for it."""
  if not ids:
    return {}
  try:
    async with session.begin_nested():
      rows = await db.rows(
        session,
        """
        SELECT id, transaktionsdatum, transaktionstext, belopp_skatteverket, transaktionsidentitet, status FROM skattekonto_transactions
         WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) AND NOT is_ignored AND journal_entry_id IS NULL
         ORDER BY id
        """,
        {"c": str(company_id), "ids": list(ids)},
      )
  except Exception as err:
    raise _search_failed(err) from err
  probes = [DirectProbe(row["id"], row["transaktionsdatum"], counter) for row in rows if (counter := await counter_of(row))]
  found = await find_direct_ledger_holders(session, company_id, probes, account)
  return {probe.id: DirectHolders(probe.counter, found[probe.id]) for probe in probes}
