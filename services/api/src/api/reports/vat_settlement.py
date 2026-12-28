"""Momsredovisning settlement proposal (port of src/lib/reports/vat-settlement.ts, issue #980): the verifikat that closes a VAT
period by clearing every 26xx account the momsrapport reads from into the redovisningskonto.

Shape of the proposed entry, booked on the period's last day or the first day after it the books accept:
  - each output VAT account is debited by its period balance and each input VAT account credited, at exact öre, so the accounts
    land on zero for the period;
  - the net goes to 2650 (credit = att betala) or 1650 (debit = att återfå) at the whole-krona amount the declaration is filed
    with (build_filed_amounts), so 2650/1650 always matches the skattekonto movement;
  - the öre gap between the two is balanced on 3740.

This is a proposal: the user reviews and edits the lines before committing, and the entry books through the normal engine with
source_type 'vat_settlement'. The declaration leaves that source type out, so booking the settlement never changes the report it
was created from.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_balance import account_balance_through
from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.entry_lines import fetch_entry_lines
from api.bookkeeping.import_vat_base import account_ruta_for
from api.bookkeeping.period_status import BookableFiscalPeriod, first_bookable_date
from api.common.dates import add_days_iso, today_iso_stockholm
from api.money import round_ore
from api.reports import vat_settlement_match as match
from api.reports.period_dates import PeriodType, calculate_period_dates, format_period_label
from api.reports.repository import VatSettlementRepository
from api.reports.vat_declaration import VatDeclarationLedger, load_vat_declaration_ledger, resolve_period_dates, rutor_from_totals, vat_clearing_accounts
from api.reports.vat_manual_filing import build_filed_amounts
from api.reports.vat_settlement_match import FILED_ROUNDING, PeriodVatBalance, SettlementVerifikat, near_filed, settles_period

_ZERO = Decimal(0)

# Redovisningskonto för moms (2650): net VAT to pay (credit).
VAT_SETTLEMENT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "vat_settlement")
# Momsfordran (1650): net VAT refund (debit).
VAT_REFUND_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "vat_receivable")
# Öres- och kronutjämning (3740): absorbs the filed whole-krona truncation gap.
VAT_ROUNDING_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "rounding")

NET_LINE_ACCOUNTS = frozenset({VAT_SETTLEMENT_ACCOUNT, VAT_REFUND_ACCOUNT, VAT_ROUNDING_ACCOUNT})


class VatSettlementProposalLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal
  line_description: NotRequired[str]


class LateSettlement(TypedDict):
  cleared: Decimal
  net: Decimal
  via: Literal["net_account", "tax_account"]


class VatSettlementExistingEntry(TypedDict):
  """A settlement entry already booked (or drafted) for the period, tagged, detected by shape or tied to it by amount."""

  id: str
  status: str
  entry_date: str
  source_type: str | None
  voucher_series: str | None
  voucher_number: int | None
  # Set on a posted momsredovisning dated after the period that settles it by amount.
  late_settlement: NotRequired[LateSettlement]


type VatSettlementDateReason = Literal["period_closed", "period_locked", "company_lock_date"]


class VatSettlementPeriod(TypedDict):
  type: PeriodType
  year: int
  period: int
  start: str
  end: str


class VatSettlementProposal(TypedDict):
  period: VatSettlementPeriod
  # Swedish period label, "Kvartal 1 2026".
  period_label: str
  # The period's last day when the books accept it, otherwise the first open date after it.
  entry_date: str
  entry_date_reason: VatSettlementDateReason | None
  description: str
  # The verifikat that settles the period; with partly_settled, only what its posted momsredovisningar left.
  lines: list[VatSettlementProposalLine]
  # Ruta 49 as filed (whole kronor, positive = att betala).
  filed_net: Decimal
  # Signed öre gap balanced on 3740 (positive = credited).
  rounding_amount: Decimal
  is_empty: bool
  partly_settled: bool
  # Newest first.
  existing_entries: list[VatSettlementExistingEntry]


def posted_vat_settlements(entries: Sequence[VatSettlementExistingEntry] | None) -> list[VatSettlementExistingEntry]:
  """postedVatSettlements: every posted settlement, in order. Each one gates re-booking on its own (#3646)."""
  return [e for e in entries or () if e["status"] == "posted"]


def find_posted_vat_settlement(entries: Sequence[VatSettlementExistingEntry] | None) -> VatSettlementExistingEntry | None:
  """findPostedVatSettlement: the posted settlement that gates re-booking, the latest one."""
  return next(iter(posted_vat_settlements(entries)), None)


def find_draft_vat_settlement(entries: Sequence[VatSettlementExistingEntry] | None) -> VatSettlementExistingEntry | None:
  """findDraftVatSettlement: the draft settlement, ignored when a posted one already exists."""
  if find_posted_vat_settlement(entries):
    return None
  return next((e for e in entries or () if e["status"] == "draft"), None)


def vat_settlement_booking_status(entries: Sequence[VatSettlementExistingEntry] | None) -> Literal["booked", "draft", "none"]:
  """vatSettlementBookingStatus."""
  if find_posted_vat_settlement(entries):
    return "booked"
  return "draft" if find_draft_vat_settlement(entries) else "none"


def _balance_of(lines: Sequence[VatSettlementProposalLine], filed_net: Decimal) -> PeriodVatBalance:
  cleared = sum((round_ore(line["debit_amount"] - line["credit_amount"]) for line in lines if line["account_number"] not in NET_LINE_ACCOUNTS), _ZERO)
  return {"cleared": round_ore(cleared), "filed_net": filed_net}


def proposal_balance(proposal: VatSettlementProposal) -> PeriodVatBalance:
  """proposalBalance: the period's VAT as the proposal clears it (its clearing lines, debit minus credit, at exact öre)
  and ruta 49 as filed."""
  return _balance_of(proposal["lines"], proposal["filed_net"])


def first_bookable_settlement_date(
  period_end: str, locked_through: str | None, fiscal_periods: list[BookableFiscalPeriod]
) -> tuple[str, VatSettlementDateReason | None]:
  """firstBookableSettlementDate: the first date on or after the period's last day that a verifikat can be posted on, and why it
  moved. A momsredovisning for a period whose year is already closed belongs on the first open day after it: it only moves 26xx
  balances carried into the new year onto 2650/1650. A date no fiscal period covers is returned as is: the booking then answers
  VAT_SETTLEMENT_NO_FISCAL_PERIOD, which names the missing year."""
  first = first_bookable_date(period_end, locked_through, fiscal_periods)
  return first.date, first.reason


def _line(account: str, amount: Decimal, text: str | None = None) -> VatSettlementProposalLine:
  """A line of a signed amount, debit positive."""
  line: VatSettlementProposalLine = {"account_number": account, "debit_amount": max(amount, _ZERO), "credit_amount": max(-amount, _ZERO)}
  if text is not None:
    line["line_description"] = text
  return line


def _clearing_balances(ledger: VatDeclarationLedger) -> dict[str, Decimal]:
  """The period's balance on every 26xx account the declaration reads, credit minus debit (positive = owed), accounts without one
  left out. The company's own momsruta accounts are among them: their balance is in the filed net, and leaving them out would put
  the whole amount on 3740."""
  balances = {}
  for account in vat_clearing_accounts(ledger["dynamic_vat_accounts"]):
    if total := ledger["totals"].get(account):
      balance = round_ore(total["credit"] - total["debit"])
      if balance != 0:
        balances[account] = balance
  return balances


def _net_lines(net: Decimal, drain: Decimal | None) -> list[VatSettlementProposalLine]:
  """The 2650/1650 lines that move `net` (positive, more att betala; negative, more att återfå). For a whole period (`drain` None)
  it is one line, 2650 credit or 1650 debit.

  For what is left after the period's posted momsredovisningar (#3646), the whole net goes on 2650, debit or credit: the books
  cannot say whether Skatteverket has charged, refunded or corrected the period yet, and they need not, since the skattekonto
  booking books every moms row on 2650, a refund on 1650 only when 1650 holds exactly that claim. `drain` is a claim the posted
  ones put on 1650 that 1650 still carries, moved over with the net: the period's refund or charge no longer equals it, so no
  refund would clear 1650."""
  if drain is None:
    if net == 0:
      return []
    return [_line(VAT_SETTLEMENT_ACCOUNT, -net, "Moms att betala") if net > 0 else _line(VAT_REFUND_ACCOUNT, -net, "Moms att återfå")]
  # The texts name the accounts: a line can lower a debt or a claim as well as add one.
  on_payable = round_ore(net - drain)
  return [
    *([_line(VAT_REFUND_ACCOUNT, -drain, "Momsfordran")] if drain > 0 else []),
    *([_line(VAT_SETTLEMENT_ACCOUNT, -on_payable, "Redovisningskonto för moms")] if on_payable != 0 else []),
  ]


def _clearing_lines(balances: Mapping[str, Decimal], net: Decimal, drain: Decimal | None = None) -> tuple[list[VatSettlementProposalLine], Decimal]:
  """The verifikat that clears these balances at exact öre and moves `net` to 2650/1650 as _net_lines picks, and its öre gap, on
  3740 (positive = credited). A credit balance clears with a debit and vice versa: the same formula handles credit-note-heavy
  periods where an account sits on the "wrong" side."""
  lines = [_line(account, balance) for account, balance in balances.items() if balance != 0]
  if not lines:
    return [], _ZERO
  lines += _net_lines(net, drain)
  gap = round_ore(sum((line["debit_amount"] - line["credit_amount"] for line in lines), _ZERO))
  if gap != 0:
    lines.append(_line(VAT_ROUNDING_ACCOUNT, -gap, "Öres- och kronutjämning"))
  return lines, gap


def _filed_net(ledger: VatDeclarationLedger) -> Decimal:
  return build_filed_amounts(ledger["rutor"])["net"]


def _cleared_past_balance(balance: Decimal, cleared: Decimal, natural: int) -> bool:
  """Whether the momsredovisningar cleared an account past zero by a krona or more: more than the period's balance on it, anything
  where the period has none, or a clearing the usual way of a balance a later verifikat turned to the other side, all of which is
  then past it (`natural` is the side the account's ruta reads it on: 1 credit, output VAT; -1 debit, ruta 48; 0 unknown). Under a
  krona past zero is left alone: it is the öre of an earlier period a momsredovisning swept."""
  after = round_ore(balance - cleared)
  past_balance = after < 0 if balance > 0 else after > 0 if balance < 0 else after != 0
  turned = not past_balance and natural * balance < 0 and natural * cleared > 0
  past = abs(after) if past_balance else abs(cleared) if turned else _ZERO
  return past >= FILED_ROUNDING


def _capped_left(balance: Decimal, cleared: Decimal) -> Decimal:
  """What is left never past zero: what was cleared off the balance, the balance when moved the wrong way."""
  after = round_ore(balance - cleared)
  return min(balance, max(after, _ZERO)) if balance > 0 else max(balance, min(after, _ZERO)) if balance < 0 else _ZERO


def _takes_back(balance: Decimal, cleared: Decimal, carried: Decimal, natural: int) -> bool:
  """Whether the rest takes back what was cleared past zero: nothing (öre aside) stands on that side."""
  if not _cleared_past_balance(balance, cleared, natural):
    return False
  return (carried if round_ore(balance - cleared) < 0 else -carried) < FILED_ROUNDING


def balance_left_to_clear(balance: Decimal, cleared: Decimal, carried: Decimal, natural: int = 0) -> Decimal:
  """balanceLeftToClear: what is left of a period balance after the period's own posted momsredovisningar (crm#1855). `balance` is
  the period's (credit minus debit), `cleared` what they moved on the account (debit minus credit), `carried` what else stands on
  the account at the period's end (credit minus debit): balances carried in, an opening balance the declaration leaves out, other
  periods' momsredovisningar dated inside it.

  What they cleared off the balance is taken off it, and a move the wrong way leaves the balance as it is. One cleared past zero
  may also have taken a balance the books carry on that side, and the amounts cannot say whether it did: then it stays as that,
  never past zero. With none there, what it cleared past the period's balance was the period's own and is no longer there: a
  verifikat dated in the period lowered the account after it (a credit note, #3624), so the rest takes it back, a balance on the
  other side. A rest decides its accounts together (rest_left_to_clear)."""
  return round_ore(balance - cleared) if _takes_back(balance, cleared, carried, natural) else _capped_left(balance, cleared)


class RestRow(TypedDict):
  balance: Decimal
  cleared: Decimal
  carried: Decimal
  natural: int


def rest_left_to_clear(rows: Sequence[RestRow]) -> list[Decimal]:
  """restLeftToClear: balance_left_to_clear over every account of a rest, decided together. When a momsredovisning cleared one
  account past zero where a balance stands on that side, the net reads its excess as that balance: taking back on another account
  beside it would leave 2650 off ruta 49. Every account then keeps what is left never past zero."""
  if any(_cleared_past_balance(r["balance"], r["cleared"], r["natural"]) and not _takes_back(**r) for r in rows):
    return [_capped_left(r["balance"], r["cleared"]) for r in rows]
  return [balance_left_to_clear(**r) for r in rows]


class PeriodRange(TypedDict):
  type: PeriodType
  start: str
  end: str


async def vat_period_holding(session: AsyncSession, company_id: UUID | str, period_type: PeriodType, day: str) -> PeriodRange:
  """vatPeriodHolding: the momsperiod of the same cadence that holds a date: its calendar month or quarter, or for helårsmoms the
  räkenskapsår (the fiscal period covering it, the calendar year when none does)."""
  if period_type == "yearly" and (year := await VatSettlementRepository(session, company_id).fiscal_period_holding(day)):
    return {"type": period_type, "start": year["period_start"], "end": year["period_end"]}
  month = int(day[5:7])
  period = month if period_type == "monthly" else (month + 2) // 3 if period_type == "quarterly" else 1
  start, end = calculate_period_dates(period_type, int(day[:4]), period)
  return {"type": period_type, "start": start, "end": end}


class _Proposing:
  """One proposal being built: the period asked for, its ledger, and the VAT balances of the other periods it is compared with,
  each period's ledger read once."""

  def __init__(self, session: AsyncSession, company_id: UUID | str, period: PeriodRange, ledger: VatDeclarationLedger, entry_date: str) -> None:
    self.session = session
    self.company_id = company_id
    self.period = period
    self.ledger = ledger
    self.entry_date = entry_date
    self.filed_net = _filed_net(ledger)
    self.lines, self.rounding = _clearing_lines(_clearing_balances(ledger), self.filed_net)
    self.balance = _balance_of(self.lines, self.filed_net)
    self._ledgers = {(period["start"], period["end"]): ledger}
    self._balances = {(period["start"], period["end"]): self.balance}
    self._carried: dict[tuple[str, str], Decimal] = {}

  async def _ledger_of(self, period: PeriodRange) -> VatDeclarationLedger:
    key = (period["start"], period["end"])
    if key not in self._ledgers:
      self._ledgers[key] = await load_vat_declaration_ledger(self.session, self.company_id, *key)
    return self._ledgers[key]

  async def balance_of(self, period: PeriodRange) -> PeriodVatBalance:
    key = (period["start"], period["end"])
    if key not in self._balances:
      ledger = await self._ledger_of(period)
      net = _filed_net(ledger)
      self._balances[key] = _balance_of(_clearing_lines(_clearing_balances(ledger), net)[0], net)
    return self._balances[key]

  async def carried_into(self, period: PeriodRange) -> Decimal:
    key = (period["start"], period["end"])
    if key not in self._carried:
      ledger = await self._ledger_of(period)
      self._carried[key] = await match.carried_into_period(self.session, self.company_id, ledger["counted_opening_balances"])
    return self._carried[key]

  async def period_holding(self, day: str) -> PeriodRange:
    return await vat_period_holding(self.session, self.company_id, self.period["type"], day)

  async def previous_period_settlements(self, candidate_ids: Sequence[str]) -> set[str]:
    """previousPeriodSettlements: the posted momsredovisningar dated inside the period that settle the period before it instead.
    One booked on the filing or debit day lies inside the next period (crm#1316), and its shape alone would count it as this
    period's own. It is the previous period's when it clears neither this period's balances nor what an opening balance the
    declaration counts in it, but exactly the previous period's, and nothing dated in the previous period settles that one.
    Anything less certain stays this period's, so it gates booking as before."""
    settlements = await match.summarize_settlements(self.session, self.company_id, candidate_ids)
    suspects = [s for s in settlements if not near_filed(s["cleared"], self.balance["cleared"])]
    if not suspects:
      return set()
    previous = await self.period_holding(add_days_iso(self.period["start"], -1))
    previous_balance = await self.balance_of(previous)
    carried = await self.carried_into(self.period)
    previous_own = await match.settlements_dated(self.session, self.company_id, previous["start"], previous["end"])
    if any(settles_period(s, previous_balance) for s in previous_own):
      return set()
    return {
      s["journal_entry_id"]
      for s in suspects
      if settles_period(s, previous_balance) and not (abs(carried) >= FILED_ROUNDING and near_filed(s["cleared"], carried))
    }

  async def carried_balance_settlements(self, candidate_ids: Sequence[str], earlier: set[str]) -> set[str]:
    """carriedBalanceSettlements: the posted momsredovisningar recognised by shape and dated inside the period that settle a
    balance carried in from before it (crm#1755). A corrected declaration for an older period is often settled as its difference
    only, a 26xx account straight against the skattekonto, on the day Skatteverket debits it.

    It is not this period's when it clears neither the period's net nor, on any moms account it moves, the period's balance in
    full, and on every one of them exactly what the books carried into the period, less what the earlier periods'
    momsredovisningar dated inside it cleared. An opening balance the period's declaration counts is both the period's and carried
    in, so nothing is set apart then. Anything less certain stays this period's."""
    if not candidate_ids or any(e["status"] == "posted" for e in self.ledger["counted_opening_balances"]):
      return set()
    own = {
      line["account_number"]: round_ore(line["debit_amount"] - line["credit_amount"]) for line in self.lines if line["account_number"] not in NET_LINE_ACCOUNTS
    }
    moved = await match.cleared_by_account(self.session, self.company_id, [*candidate_ids, *earlier])

    def clears_none_of_the_periods_own(accounts: Mapping[str, Decimal]) -> bool:
      if near_filed(round_ore(sum(accounts.values(), _ZERO)), self.balance["cleared"]):
        return False
      return not any(near_filed(amount, own.get(account, _ZERO)) for account, amount in accounts.items())

    suspects = [entry_id for entry_id in candidate_ids if entry_id in moved and clears_none_of_the_periods_own(moved[entry_id])]
    if not suspects:
      return set()
    carried = await match.vat_balances_carried_into(self.session, self.company_id, self.period["start"])
    if carried is None:
      return set()
    for entry_id in earlier:
      for account, amount in moved.get(entry_id, {}).items():
        carried[account] = round_ore(carried.get(account, _ZERO) - amount)

    def clears_carried(account: str, amount: Decimal) -> bool:
      left = carried.get(account, _ZERO)
      return abs(left) >= FILED_ROUNDING and near_filed(amount, left)

    return {entry_id for entry_id in suspects if all(clears_carried(*move) for move in moved[entry_id].items())}

  async def late_settlement(self) -> SettlementVerifikat | None:
    """lateSettlement: the momsredovisning dated after the period that settles it, if one does (crm#1316): it clears exactly the
    period's balances and moves the filed net, to 2650/1650 or straight to the skattekonto. It is not this period's when it is the
    own momsredovisning of the period it is dated in (it clears that period's activity, an opening balance its declaration counts
    aside) or of a period between the two: equal VAT in two periods is common, and the latest period it fits is the one it was
    booked for."""
    if abs(self.balance["filed_net"]) < FILED_ROUNDING:
      return None
    end = self.period["end"]
    candidates = await match.settlements_dated(self.session, self.company_id, add_days_iso(end, 1), match.late_settlement_lookup_end(end, self.entry_date))
    for candidate in candidates:
      if not settles_period(candidate, self.balance):
        continue
      dated_in = await self.period_holding(candidate["entry_date"])
      own, carried = await self.balance_of(dated_in), await self.carried_into(dated_in)
      if near_filed(candidate["cleared"], round_ore(own["cleared"] - carried)):
        continue
      if not await self._settles_a_period_between(candidate, dated_in):
        return candidate
    return None

  async def _settles_a_period_between(self, candidate: SettlementVerifikat, dated_in: PeriodRange) -> bool:
    between = await self.period_holding(add_days_iso(dated_in["start"], -1))
    while between["end"] > self.period["end"]:
      if settles_period(candidate, await self.balance_of(between)):
        return True
      between = await self.period_holding(add_days_iso(between["start"], -1))
    return False

  async def remaining_lines(self, settlements: Sequence[VatSettlementExistingEntry]) -> tuple[list[VatSettlementProposalLine], Decimal] | None:
    """remainingSettlementLines: the lines for what is still left of the period's VAT when its own posted momsredovisningar no
    longer clear it exactly (crm#1855): a settlement that came with an import mid-period, a verifikat added after the period was
    settled, a credit note that lowered an account after they cleared it (#3624), a quarter settled month by month and not
    finished. The full period's lines would clear a second time what those verifikat already moved. Each account keeps what the
    settlements left on it (rest_left_to_clear), and the net is the filed net less the net they placed for the period's own
    balances.

    None, and the full-period lines stand, when the period has no posted momsredovisning of its own, when those cleared the period
    in full (under a krona left on every account), or when they moved none of the period's balances."""
    if not settlements:
      return None
    moved = await match.moved_by_account(self.session, self.company_id, [e["id"] for e in settlements], [VAT_ROUNDING_ACCOUNT])
    cleared: dict[str, Decimal] = {}
    for accounts in moved.values():
      for account, amount in accounts.items():
        cleared[account] = round_ore(cleared.get(account, _ZERO) + amount)
    # Debit minus credit, so 1650's debit is the claim it holds.
    on_receivable, on_rounding = cleared.pop(VAT_REFUND_ACCOUNT, _ZERO), cleared.pop(VAT_ROUNDING_ACCOUNT, _ZERO)
    cleared.pop(VAT_SETTLEMENT_ACCOUNT, None)

    # An account the period has no balance on is read too when they moved it: a credit note that cancelled the sale they cleared
    # leaves it at zero.
    own = _clearing_balances(self.ledger)
    balances = {
      account: own.get(account, _ZERO) for account in vat_clearing_accounts(self.ledger["dynamic_vat_accounts"]) if account in own or account in cleared
    }
    rows = await self._rest_rows(balances, cleared, settlements, moved)
    left = dict(zip(balances, rest_left_to_clear(rows), strict=True))
    if all(abs(rest) < FILED_ROUNDING for rest in left.values()) or left == balances:
      return None

    net = round_ore(self.filed_net - self._placed_net({account: round_ore(balances[account] - rest) for account, rest in left.items()}, cleared, on_rounding))
    # With no net the period's total is unchanged, so a refund of the claim still matches 1650: the claim stays.
    claim = max(round_ore(on_receivable), _ZERO)
    drains = net != 0 and claim > 0 and await self._receivable_still_holds(claim, min(e["entry_date"] for e in settlements))
    return _clearing_lines(left, net, claim if drains else _ZERO)

  async def _rest_rows(
    self,
    balances: Mapping[str, Decimal],
    cleared: Mapping[str, Decimal],
    settlements: Sequence[VatSettlementExistingEntry],
    moved: Mapping[str, Mapping[str, Decimal]],
  ) -> list[RestRow]:
    # The side each account's ruta reads it on, as the declaration resolves it.
    ruta_of = account_ruta_for(self.ledger["dynamic_vat_accounts"])
    dated_in = [e["id"] for e in settlements if e["entry_date"] <= self.period["end"]]
    rows: list[RestRow] = []
    for account, balance in balances.items():
      amount = cleared.get(account, _ZERO)
      box = ruta_of(account)
      natural = -1 if box == "ruta48" else 1 if box else 0
      carried = _ZERO
      if _cleared_past_balance(balance, amount, natural):
        # What else stands on the account at the period's end: its balance there, less the period's own, plus what its own
        # momsredovisningar dated in it moved off it.
        standing = await account_balance_through(self.session, self.company_id, account, self.period["end"])
        if standing is None:
          raise RuntimeError(f"moms account {account} balance read failed")
        carried = round_ore(-standing - balance + sum((moved.get(entry_id, {}).get(account, _ZERO) for entry_id in dated_in), _ZERO))
      rows.append({"balance": balance, "cleared": amount, "carried": carried, "natural": natural})
    return rows

  def _placed_net(self, covered: Mapping[str, Decimal], cleared: Mapping[str, Decimal], on_rounding: Decimal) -> Decimal:
    """The net the posted momsredovisningar placed for the period's own balances. A settlement in whole kronor put the öre of what
    it covered on 3740 (a credit there is öre it did not place as net), so that is the öre sum less its 3740. One that moved more
    than the period's own balances (a balance carried in) may owe its öre to that part: then it is the whole-krona net the
    declaration files for what they covered. Either way the rest carries no öre to 2650 a second time."""
    if any(round_ore(amount - covered.get(account, _ZERO)) != 0 for account, amount in cleared.items()):
      totals = {account: {"debit": max(-amount, _ZERO), "credit": max(amount, _ZERO)} for account, amount in covered.items()}
      return build_filed_amounts(rutor_from_totals(totals, self.ledger["dynamic_vat_accounts"]))["net"]
    return round_ore(sum(covered.values(), _ZERO) + on_rounding)

  async def _receivable_still_holds(self, claim: Decimal, posted_from: str) -> bool:
    """receivableStillHolds: whether 1650 still carries the claim the period's posted momsredovisningar put there: its balance on
    today or the rest's own date, whichever is later, covers the claim, and no refund of it was booked off 1650 since they were
    posted. A refund is a credit on 1650 within a krona of the claim, the match the skattekonto booking makes before it books a
    refund there. Other claims on 1650 do not stop the move."""
    through = max(self.entry_date, today_iso_stockholm())
    balance = await account_balance_through(self.session, self.company_id, VAT_REFUND_ACCOUNT, through)
    if balance is None:
      raise RuntimeError("momsfordran balance read failed")
    if round_ore(balance - claim) < 0:
      return False
    lines = await fetch_entry_lines(
      self.session,
      line_columns="credit_amount",
      filter_entries=lambda q: (
        q.eq("company_id", self.company_id).eq("status", "posted").neq("source_type", "storno").gte("entry_date", posted_from).lte("entry_date", through)
      ),
      filter_lines=lambda q: q.eq("account_number", VAT_REFUND_ACCOUNT),
      attach_entries_as=None,
    )
    credited = [Decimal(str(line["credit_amount"] or 0)) for line in lines]
    return not any(credit > 0 and abs(round_ore(credit - claim)) <= FILED_ROUNDING for credit in credited)


@dataclass(frozen=True, slots=True)
class _Tagged:
  """A vat_settlement verifikat with the text it was booked under."""

  entry: VatSettlementExistingEntry
  description: str | None


async def _tagged_settlements(repository: VatSettlementRepository, period: PeriodRange, entry_date: str, description: str) -> list[_Tagged]:
  """A settlement dated after the period (its year was closed) lies outside the period's own range, so the lookup reaches the
  proposed date. Out there only a verifikat with this period's own text counts: several periods of a closed year all move to the
  same first open day, and one period's settlement must not gate another's."""
  rows = await repository.tagged_settlements(period["start"], max(entry_date, period["end"]))
  tagged = [_Tagged({key: value for key, value in row.items() if key != "description"}, row["description"]) for row in rows]  # type: ignore[arg-type]
  return [t for t in tagged if t.entry["entry_date"] <= period["end"] or t.description == description]


async def _existing_entries(proposing: _Proposing, tagged: Sequence[_Tagged], description: str) -> list[VatSettlementExistingEntry]:
  """The period's own settlements: the tagged ones and those recognised by shape (#984), without those that settle the period
  before it or a balance carried in from before it. A storno is the cancellation of a settlement and must not gate, or annullera
  could never re-enable the button. Only posted entries gate by shape: an unposted draft has no balance effect."""
  shaped = [e for e in proposing.ledger["settlement_shaped_entries"] if e["status"] == "posted" and e["source_type"] != "storno"]
  # A posted one dated inside the period without this period's text may be the previous period's, booked on its filing or debit day.
  other_text = [t.entry["id"] for t in tagged if t.entry["status"] == "posted" and t.description != description]
  earlier = await proposing.previous_period_settlements([*(e["id"] for e in shaped), *other_text])
  carried_over = await proposing.carried_balance_settlements([e["id"] for e in shaped if e["id"] not in earlier], earlier)
  not_ours = earlier | carried_over
  return [e for e in (*(t.entry for t in tagged), *shaped) if e["id"] not in not_ours]  # type: ignore[misc]


def _as_existing(late: SettlementVerifikat) -> VatSettlementExistingEntry:
  return {
    "id": late["journal_entry_id"],
    "status": late["status"],
    "entry_date": late["entry_date"],
    "source_type": late["source_type"],
    "voucher_series": late["voucher_series"],
    "voucher_number": late["voucher_number"],
    "late_settlement": {"cleared": late["cleared"], "net": late["net"], "via": late["via"]},
  }


def _listed(existing: Sequence[VatSettlementExistingEntry]) -> list[VatSettlementExistingEntry]:
  """Newest first. Every posted one stays, since each gates booking the period again and the notices name them all (#3646); only
  drafts are capped, at five."""
  newest_first = sorted(existing, key=lambda e: e["entry_date"], reverse=True)
  drafts = [e["id"] for e in newest_first if e["status"] != "posted"][:5]
  return [e for e in newest_first if e["status"] == "posted" or e["id"] in drafts]


async def build_vat_settlement_proposal(
  session: AsyncSession, company_id: UUID | str, period_type: PeriodType, year: int, period: int, *, fiscal_period_id: UUID | str | None = None
) -> VatSettlementProposal:
  """buildVatSettlementProposal: the settlement verifikat proposal of a VAT period. Reads the rutor from the same definition as the
  momsdeklaration (load_vat_declaration_ledger), so the net it books is the whole-krona net the eSKD file, the PDF and the
  Skatteverket integration file."""
  # Yearly (helårsmoms) resolves to the räkenskapsår bounds, the same resolution as the declaration itself.
  bounds = await resolve_period_dates(session, company_id, period_type, year, period, fiscal_period_id)
  span: PeriodRange = {"type": period_type, "start": bounds["start"], "end": bounds["end"]}
  period_label = format_period_label(period_type, year, period)
  description = f"Momsredovisning {period_label}"

  repository = VatSettlementRepository(session, company_id)
  ledger = await load_vat_declaration_ledger(session, company_id, span["start"], span["end"])
  fiscal_periods: Any = await repository.fiscal_periods_ending_from(span["end"])
  entry_date, reason = first_bookable_settlement_date(span["end"], await repository.locked_through(), fiscal_periods)

  proposing = _Proposing(session, company_id, span, ledger, entry_date)
  existing = await _existing_entries(proposing, await _tagged_settlements(repository, span, entry_date, description), description)
  posted = posted_vat_settlements(existing)
  # The period's own posted momsredovisningar may have cleared only part of it, or an account past what a later credit note left:
  # the lines shown are then what is left, not the full period again. A rest can be left on a period with no VAT of its own.
  remaining = await proposing.remaining_lines(posted)
  # None posted yet: one dated after the period may settle it by amount, and booking another would clear its accounts twice.
  if proposing.lines and not posted and (late := await proposing.late_settlement()):
    existing.append(_as_existing(late))

  lines, rounding = remaining or (proposing.lines, proposing.rounding)
  return {
    "period": {"type": period_type, "year": year, "period": period, "start": span["start"], "end": span["end"]},
    "period_label": period_label,
    "entry_date": entry_date,
    "entry_date_reason": reason,
    "description": description,
    "lines": lines,
    "filed_net": proposing.filed_net,
    "rounding_amount": rounding,
    "is_empty": not lines,
    "partly_settled": remaining is not None,
    "existing_entries": _listed(existing),
  }
