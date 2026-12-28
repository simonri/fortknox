"""Which momsperiod a momsredovisning settles, read by amount (port of src/lib/reports/vat-settlement-match.ts, crm#1316).

A momsredovisning is often dated outside the period it settles: on the day Skatteverket moves ruta 49 on the skattekonto, on the
filing day, or on the first open day after a closed year. So a verifikat dated inside one period can be the previous period's,
and a period can be settled by one dated after it. The date cannot tell; the amounts can: it clears exactly that period's VAT
balances and moves its filed net, to 2650/1650 or straight to the skattekonto.

Which verifikat count as a momsredovisning at all is get_vat_declaration_totals' decision (its settlement shapes), never a second
copy of it here; the tagged ones it leaves out by source type are read beside it.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso
from api.common.zod import js_trim
from api.money import round_ore, to_double
from api.reports.repository import VatSettlementRepository
from api.reports.trial_balance import generate_trial_balance
from api.reports.vat_accounts import VAT_SETTLEMENT_NET_ACCOUNTS
from api.reports.vat_declaration import fetch_vat_account_totals, is_moms_account

# Ruta 49 is filed in whole kronor (öretal faller bort): the net may differ from the öre sum by under a krona.
FILED_ROUNDING = 1

# Öres- och kronutjämning, where the momsredovisning books the öre gap.
_ROUNDING_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "rounding")
_ZERO = Decimal(0)

# Days after a period's end a momsredovisning dated late is looked for: the latest statutory due date (SFL 26 kap.
# 33-33b §§) plus the time Skatteverket's debit and the verifikat that follows it take. What ties a verifikat to the
# period is its amount; the window only bounds the search.
LATE_LOOKAHEAD_DAYS = 400


class PeriodVatBalance(TypedDict):
  """A period's VAT as its momsredovisning clears it."""

  # The balances on the accounts the momsredovisning clears, as their net (credit minus debit), at exact öre.
  cleared: Decimal
  # Ruta 49 as filed, whole kronor (positive = att betala).
  filed_net: Decimal


class SettlementVerifikat(TypedDict):
  """A posted momsredovisning verifikat, summed the way a period's balances are."""

  journal_entry_id: str
  entry_date: str
  status: str
  source_type: str | None
  voucher_series: str | None
  voucher_number: int | None
  # Voucher and text, "A13 Moms 2024".
  label: str
  # Debit minus credit over its 26xx lines but 2650: the VAT balances it clears.
  cleared: Decimal
  # What it moves to 2650/1650, or else to the skattekonto: credit minus debit (positive = att betala).
  net: Decimal
  via: Literal["net_account", "tax_account"]


def near_filed(a: Decimal, b: Decimal) -> bool:
  """nearFiled: within the krona a filed amount is cut by, in doubles as the TS compares."""
  return abs(to_double(a) - to_double(b)) < FILED_ROUNDING


def settles_period(settlement: SettlementVerifikat, period: PeriodVatBalance) -> bool:
  """settlesPeriod: the verifikat clears exactly the period's VAT balances and moves the net as filed (or at öre). A
  period with no net to file has nothing a verifikat could be tied to by amount."""
  if abs(period["filed_net"]) < FILED_ROUNDING:
    return False
  return near_filed(settlement["cleared"], period["cleared"]) and (
    near_filed(settlement["net"], period["filed_net"]) or near_filed(settlement["net"], period["cleared"])
  )


def late_settlement_lookup_end(period_end: str, proposed_entry_date: str) -> str:
  """lateSettlementLookupEnd: the last day a momsredovisning dated after the period is looked for; never before the date
  the proposal itself would book on."""
  return max(proposed_entry_date, add_days_iso(period_end, LATE_LOOKAHEAD_DAYS))


async def _lines_of(session: AsyncSession, company_id: UUID | str, ids: Sequence[str], entry_columns: str | None = None) -> list[dict[str, Any]]:
  """The lines of these verifikat, the verifikat attached to each when its columns are asked for."""
  if not ids:
    return []
  return await fetch_entry_lines(
    session,
    entry_columns=entry_columns,
    line_columns="account_number, debit_amount, credit_amount",
    filter_entries=lambda q: q.eq("company_id", company_id).in_("id", list(ids)),
    attach_entries_as="journal_entries" if entry_columns else None,
  )


def _debit_less_credit(line: Mapping[str, Any]) -> Decimal:
  return Decimal(str(line["debit_amount"] or 0)) - Decimal(str(line["credit_amount"] or 0))


async def summarize_settlements(session: AsyncSession, company_id: UUID | str, ids: Sequence[str]) -> list[SettlementVerifikat]:
  """summarizeSettlements: the momsredovisningar with these ids, oldest first, each summed: what it clears and where its net
  went."""
  by_entry: dict[str, list[dict[str, Any]]] = {}
  for line in await _lines_of(session, company_id, ids, "entry_date, status, source_type, voucher_series, voucher_number, description"):
    by_entry.setdefault(line["journal_entry_id"], []).append(line)
  settlements = [_settlement(entry_id, lines) for entry_id, lines in by_entry.items()]
  return sorted(settlements, key=lambda s: (s["entry_date"], s["journal_entry_id"]))


def _settlement(entry_id: str, lines: Sequence[Mapping[str, Any]]) -> SettlementVerifikat:
  head = lines[0]["journal_entries"]
  on_net = [line for line in lines if line["account_number"] in VAT_SETTLEMENT_NET_ACCOUNTS]
  rest = [line for line in lines if line["account_number"] not in VAT_SETTLEMENT_NET_ACCOUNTS]
  # A pure skattekonto movement has nothing else: what is left are its 1630 (or 2012) lines.
  on_other = [line for line in rest if not is_moms_account(line["account_number"]) and line["account_number"] != _ROUNDING_ACCOUNT]
  voucher = format_voucher(head) if head["voucher_number"] else ""
  return {
    "journal_entry_id": entry_id,
    "entry_date": head["entry_date"],
    "status": head["status"],
    "source_type": head["source_type"],
    "voucher_series": head["voucher_series"],
    "voucher_number": head["voucher_number"],
    "label": js_trim(f"{voucher} {head['description'] or ''}"),
    "cleared": round_ore(sum((_debit_less_credit(line) for line in rest if is_moms_account(line["account_number"])), _ZERO)),
    "net": round_ore(sum((-_debit_less_credit(line) for line in on_net or on_other), _ZERO)),
    "via": "net_account" if on_net else "tax_account",
  }


async def cleared_by_account(session: AsyncSession, company_id: UUID | str, ids: Sequence[str]) -> dict[str, dict[str, Decimal]]:
  """clearedByAccount: what each verifikat moves on each moms account a momsredovisning clears, debit minus credit per 26xx
  account but 2650/1650, by verifikat id. A verifikat that moves none is left out."""
  moved = await moved_by_account(session, company_id, ids)
  cleared = {
    entry_id: {account: amount for account, amount in accounts.items() if account not in VAT_SETTLEMENT_NET_ACCOUNTS} for entry_id, accounts in moved.items()
  }
  return {entry_id: accounts for entry_id, accounts in cleared.items() if accounts}


async def moved_by_account(
  session: AsyncSession, company_id: UUID | str, ids: Sequence[str], also_accounts: Sequence[str] = ()
) -> dict[str, dict[str, Decimal]]:
  """movedByAccount: cleared_by_account with 2650/1650 kept, for a reader that needs both from one read, and `also_accounts`
  beside them. An account a verifikat nets to nothing on is left out."""
  read = {*VAT_SETTLEMENT_NET_ACCOUNTS, *also_accounts}
  moved: dict[str, dict[str, Decimal]] = {}
  for line in await _lines_of(session, company_id, ids):
    account = line["account_number"]
    if is_moms_account(account) or account in read:
      accounts = moved.setdefault(line["journal_entry_id"], {})
      accounts[account] = accounts.get(account, _ZERO) + _debit_less_credit(line)
  return {entry_id: {account: rounded for account, amount in accounts.items() if (rounded := round_ore(amount)) != 0} for entry_id, accounts in moved.items()}


async def vat_balances_carried_into(session: AsyncSession, company_id: UUID | str, period_start: str) -> dict[str, Decimal] | None:
  """vatBalancesCarriedInto: what the books carry on each moms account into a period from before it (crm#1755): the balance on
  its first day as the balance sheet reads it, credit minus debit, the side the proposal clears. None when no räkenskapsår holds
  the day."""
  year = await VatSettlementRepository(session, company_id).fiscal_period_holding(period_start)
  if year is None:
    return None
  # The chart only labels the rows; the amounts never depend on it.
  balance = await generate_trial_balance(session, company_id, year["id"], closing_entry="include", from_date=period_start, chart=[])
  return {
    row["account_number"]: round_ore(row["opening_credit"] - row["opening_debit"])
    for row in balance["rows"]
    if is_moms_account(row["account_number"]) and row["account_number"] not in VAT_SETTLEMENT_NET_ACCOUNTS
  }


async def settlements_dated(session: AsyncSession, company_id: UUID | str, from_: str, to: str) -> list[SettlementVerifikat]:
  """settlementsDated: the posted momsredovisningar dated from `from_` through `to`, oldest first: tagged vat_settlement,
  or by either settlement shape of get_vat_declaration_totals; never a storno of one."""
  if to < from_:
    return []
  ledger = await fetch_vat_account_totals(session, company_id, from_, to)
  shaped = [e["id"] for e in ledger["settlement_shaped_entries"] if e["status"] == "posted" and e["source_type"] != "storno"]
  tagged = await VatSettlementRepository(session, company_id).posted_settlement_ids(from_, to)
  return await summarize_settlements(session, company_id, list(dict.fromkeys([*shaped, *tagged])))


async def carried_into_period(session: AsyncSession, company_id: UUID | str, counted_opening_balances: Sequence[Mapping[str, Any]]) -> Decimal:
  """carriedIntoPeriod: what the opening balances a period's declaration counts (crm#1333) carry onto the moms accounts, credit
  minus debit: part of the period's own balances. Posted ones only: a reversed IB and its storno net to nothing."""
  ids = [e["id"] for e in counted_opening_balances if e["status"] == "posted"]
  carried = _ZERO
  for line in await _lines_of(session, company_id, ids):
    if is_moms_account(line["account_number"]) and line["account_number"] not in VAT_SETTLEMENT_NET_ACCOUNTS:
      carried -= _debit_less_credit(line)
  return round_ore(carried)
