"""Which counter account a skattekonto event books on (extensions/general/skatteverket/lib/skattekonto-booking.ts, the rule half): the
`skattekonto_rules` seeds and the company's own, in priority order, behind the booking and the list's suggestion alike.

A seed rule's account follows the books in three cases: a VAT refund clears the 1650 receivable, an arbetsgivaravgift the account the
company's own liability sits on, and a rot/rut set-off under kontantmetoden books its begäran's payout. A company's own rule is kept
as it is. Anstånd has no seed rule on purpose: it defers the saldo at Skatteverket and moves nothing in the ledger."""

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_balance import account_balance_through
from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.accounts.bas_reference import get_bas_reference
from api.bookkeeping.rot_rut_entries import RotRutPayoutLeg
from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.common.dates import today_iso_stockholm
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.skatteverket_types import SkattekontoBookingSuggestion
from api.common.zod import js_trim
from api.companies.entity_type import EntityType, books_current_tax, resolve_company_entity_type
from api.invoices import service as invoices
from api.invoices.rot_rut_receivable import get_payout_ore_rounding
from api.money import round_ore
from api.reconciliation import db
from api.reports.vat_settlement import VAT_REFUND_ACCOUNT, VAT_SETTLEMENT_ACCOUNT
from api.salary.account_mapping import SALARY_ACCOUNTS
from api.salary.agi.avgifter_liability_account import find_avgifter_liability_account
from api.skatteverket.service import resolve_skattekonto_account

log = create_logger("skatteverket/skattekonto-booking")

PRIMARY_SEK_SENTINEL = "__PRIMARY_SEK__"
"""What the seed rules for in- and utbetalning name: the company's primary bank account, resolved when booking."""

VAT_REFUND_ROUNDING_LIMIT = Decimal(1)
"""The largest gap between a VAT refund and the 1650 receivable booked as rounding on 3740: periods filed before the declaration took the
settlement's own whole kronor, or typed in by hand, differ by a krona. A larger gap is no rounding."""

ROT_RUT_RECEIVABLE = resolve_account_role(PINNED_JURISDICTION, "rot_rut_receivable")

# Re-assessments of an earlier period keep the rule's account.
_VAT_DECISION_TEXT = re.compile(r"ompröv|beslut", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SkattekontoEvent:
  transaktionstext: str
  belopp: Decimal | None = None
  transaktionsdatum: str | None = None


def event_of(row: Mapping[str, Any]) -> SkattekontoEvent:
  return SkattekontoEvent(row["transaktionstext"], db.num(row["belopp_skatteverket"]), row.get("transaktionsdatum"))


@dataclass(frozen=True, slots=True)
class CounterAccount:
  account: str
  label: str
  # On a VAT refund that clears 1650: the refund minus the receivable, at most 1 kr either way, booked on 3740 (positive: credit). The
  # counter account then takes the receivable, not the refund.
  ore_rounding: Decimal = Decimal(0)
  # On a rot/rut set-off that pays one open begäran: the verifikat books the payout's own lines and marks the begäran paid.
  rot_rut_payout: RotRutPayoutLeg | None = None


type NoCounterAccount = Literal["employer_gated", "none"]
"""'employer_gated': a rule matched, but it is a payroll rule and the company an enskild firma that is no registered employer. "Avdragen
skatt" there is almost always A-skatt an outside employer withheld from the owner's private pay; booking 2710 would invent a liability."""

type BalanceReader = Callable[[str | None], Awaitable[Decimal | None]]


def _rule_applies_to_form(company_type: str, entity_type: EntityType) -> bool:
  """An `aktiebolag` rule describes juridisk-person tax, which an ekonomisk förening shares (IL 65 kap. 10 §); an `enskild_firma` rule
  the owner's private tax. Other forms match `all` only."""
  return company_type in ("all", entity_type) or (company_type == "aktiebolag" and books_current_tax(entity_type))


@dataclass
class SkattekontoRuleContext:
  """One read of the rules and the company's form for a whole batch. The bank account, the liability account and the accounting method
  are read when a rule first needs them."""

  session: AsyncSession
  company_id: str
  rules: Sequence[Mapping[str, Any]]
  entity_type: EntityType
  # The company's skattekonto account: the other side of every booked row.
  account: str
  employer_registered: bool = False
  _primary_bank_account: str | None = None
  _liability_accounts: dict[str, str | None] = field(default_factory=dict)
  _accounting_methods: list[str | None] = field(default_factory=list)

  async def primary_bank_account(self) -> str:
    if self._primary_bank_account is None:
      self._primary_bank_account = await resolve_primary_bank_account(self.session, self.company_id, log)
    return self._primary_bank_account

  async def avgifter_liability_account(self, day: str) -> str | None:
    if day not in self._liability_accounts:
      self._liability_accounts[day] = await find_avgifter_liability_account(self.session, self.company_id, day)
    return self._liability_accounts[day]

  async def accounting_method(self) -> str | None:
    if not self._accounting_methods:
      sql = "SELECT accounting_method FROM company_settings WHERE company_id = CAST(:c AS uuid)"
      row = await db.guarded(self.session, lambda: db.one(self.session, sql, {"c": self.company_id}), None)
      self._accounting_methods.append(row["accounting_method"] if row else None)
    return self._accounting_methods[0]

  async def vat_receivable(self, day: str | None) -> Decimal | None:
    """The 1650 balance on the day, floored at the latest ingående balans; None when it cannot be read. Never remembered: a refund
    booked earlier in a batch is already counted."""
    try:
      async with self.session.begin_nested():
        return await account_balance_through(self.session, self.company_id, VAT_REFUND_ACCOUNT, day or today_iso_stockholm())
    except Exception:
      return None

  async def resolve(self, event: SkattekontoEvent, *, vat_receivable: BalanceReader | None = None) -> CounterAccount | NoCounterAccount:
    """The counter account for the event. `vat_receivable`: how the 1650 balance is read, fresh by default."""
    rule = self._match(event)
    if rule is None:
      return "none"
    if rule["requires_employer"] and self.entity_type == "enskild_firma" and not self.employer_registered:
      return "employer_gated"
    ef_account = rule["counter_account_ef"] if self.entity_type == "enskild_firma" else None
    account = ef_account or rule["counter_account"]
    if account == PRIMARY_SEK_SENTINEL:
      account = await self.primary_bank_account()
    counter = CounterAccount(account, rule["label"] if rule["label"] is not None else event.transaktionstext)
    if rule["company_id"] is not None:
      return counter
    counter = await _clear_vat_receivable(counter, event, vat_receivable or self.vat_receivable)
    if counter.account == SALARY_ACCOUNTS["AVGIFTER_LIABILITY"]:
      # The company's payroll may book the liability on the group account 2730 (accounted#68).
      liability = await self.avgifter_liability_account(event.transaktionsdatum or today_iso_stockholm())
      counter = replace(counter, account=liability or counter.account)
    if counter.account == ROT_RUT_RECEIVABLE and event.transaktionsdatum and event.belopp and event.belopp > 0:
      leg = await self._rot_rut_payout(event.transaktionstext, event.belopp, event.transaktionsdatum)
      if leg == "refuse":
        # The payout cannot be split per invoice: no account is better than a guess.
        return "none"
      counter = replace(counter, rot_rut_payout=leg)
    return counter

  def _match(self, event: SkattekontoEvent) -> Mapping[str, Any] | None:
    """The first rule whose form, amount bounds and one of its comma-separated words fit."""
    text = event.transaktionstext.lower()
    for rule in self.rules:
      if not _rule_applies_to_form(rule["company_type"], self.entity_type):
        continue
      if event.belopp is not None:
        amount = abs(event.belopp)
        if (rule["amount_min"] is not None and amount < rule["amount_min"]) or (rule["amount_max"] is not None and amount > rule["amount_max"]):
          continue
      if any(word in text for part in rule["pattern"].split(",") if (word := js_trim(part).lower())):
        return rule
    return None

  async def _rot_rut_payout(self, transaktionstext: str, belopp: Decimal, day: str) -> RotRutPayoutLeg | Literal["refuse"] | None:
    """What a "Kvittning av utbetalning för rot- och rutarbeten" pays (#93). Under kontantmetoden the customer's payment left
    Skatteverket's share unbooked, so crediting 1513 would drive it negative and never book the share's försäljning and moms. The
    set-off is the payout itself, received on the skattekonto, of the one open begäran expecting the amount. None keeps 1513."""
    if await self.accounting_method() != "cash":
      return None
    open_requests = await invoices.load_open_rot_rut_payout_requests(self.session, self.company_id)
    match = invoices.find_rot_rut_payout_match({"amount": belopp, "currency": "SEK", "description": transaktionstext}, open_requests)
    if not match:
      return None
    request, amount = match["request"], round_ore(belopp)
    try:
      async with self.session.begin_nested():
        paid_in_full = amount >= db.num(request["requested_total"])
        ore = await get_payout_ore_rounding(self.session, self.company_id, request, amount) if paid_in_full else {"rounding": Decimal(0), "invoiceCount": 0}
        recognised = await invoices.get_payout_recognition(self.session, self.company_id, request, amount, day)
    except PortStub:
      raise
    except Exception:
      return None
    if not recognised["ok"]:
      return "refuse" if "code" in recognised else None
    if not recognised["recognition"]:
      return None
    return {
      "requestId": request["id"],
      "requestName": request["name"],
      "deductionType": request["deduction_type"],
      "amount": amount,
      "oreRounding": ore["rounding"],
      "invoiceCount": ore["invoiceCount"],
      "recognition": {"amount": recognised["recognition"]["amount"], "lines": recognised["recognition"]["lines"]},
    }


async def _clear_vat_receivable(counter: CounterAccount, event: SkattekontoEvent, read_receivable: BalanceReader) -> CounterAccount:
  """A refund that matches a 1650 receivable within 1 kr clears it: the momsavräkning puts a net receivable there, and the rule's 2650
  would leave it open against a VAT debt that does not exist."""
  if counter.account != VAT_SETTLEMENT_ACCOUNT or not event.belopp or event.belopp < 0 or _VAT_DECISION_TEXT.search(event.transaktionstext):
    return counter
  receivable = await read_receivable(event.transaktionsdatum)
  if receivable is None or receivable <= 0:
    return counter
  gap = round_ore(event.belopp - receivable)
  if abs(gap) > VAT_REFUND_ROUNDING_LIMIT:
    return counter
  reference = get_bas_reference(VAT_REFUND_ACCOUNT)
  return CounterAccount(VAT_REFUND_ACCOUNT, reference["account_name"] if reference else "Momsfordran", gap)


async def load_rule_context(session: AsyncSession, company_id: UUID | str, account: str | None = None) -> SkattekontoRuleContext:
  """`account`: the skattekonto account when the caller already resolved it."""
  c = {"c": str(company_id)}
  rules = await db.guarded(
    session,
    lambda: db.rows(
      session,
      "SELECT * FROM skattekonto_rules WHERE active AND (company_id = CAST(:c AS uuid) OR company_id IS NULL) ORDER BY priority, id",
      c,
    ),
    [],
  )
  sql = "SELECT entity_type, employer_registered, pays_salaries FROM company_settings WHERE company_id = CAST(:c AS uuid)"
  settings = await db.guarded(session, lambda: db.one(session, sql, c), None) or {}
  # employer_registered is the explicit answer, pays_salaries the onboarding one.
  registered = settings.get("employer_registered")
  return SkattekontoRuleContext(
    session,
    str(company_id),
    rules,
    await resolve_company_entity_type(session, company_id, settings.get("entity_type")),
    account or await resolve_skattekonto_account(session, company_id),
    employer_registered=(settings.get("pays_salaries") if registered is None else registered) is True,
  )


async def attach_booking_suggestions(
  session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]], account: str | None = None
) -> list[dict[str, Any]]:
  """The rows with the `booking_suggestion` a "Bokför" would use, None when no rule fits, and `booking_gate` 'requires_employer' when the
  rule that fits is gated. Only an open row Skatteverket has carried out gets one."""

  def needs_suggestion(row: Mapping[str, Any]) -> bool:
    return not row["journal_entry_id"] and row["status"] != "upcoming"

  if not any(needs_suggestion(row) for row in rows):
    return [{**row, "booking_suggestion": None} for row in rows]
  ctx = await load_rule_context(session, company_id, account)
  # A suggestion posts nothing, so the refunds already suggested are taken off in row order, the order a batch books them: two refunds
  # must not both be shown clearing one receivable.
  balances: dict[str | None, Decimal | None] = {}
  suggested: list[tuple[str | None, Decimal]] = []

  async def remaining_receivable(day: str | None) -> Decimal | None:
    if day not in balances:
      balances[day] = await ctx.vat_receivable(day)
    balance = balances[day]
    if balance is None:
      return None
    return round_ore(balance - sum((amount for taken, amount in suggested if not day or not taken or taken <= day), Decimal(0)))

  enriched: list[dict[str, Any]] = []
  for row in rows:
    counter = await ctx.resolve(event_of(row), vat_receivable=remaining_receivable) if needs_suggestion(row) else "none"
    if isinstance(counter, str):
      enriched.append({**row, "booking_suggestion": None, **({"booking_gate": "requires_employer"} if counter == "employer_gated" else {})})
      continue
    if counter.account == VAT_REFUND_ACCOUNT:
      # The receivable, not the refund.
      suggested.append((row["transaktionsdatum"], round_ore(db.num(row["belopp_skatteverket"]) - counter.ore_rounding)))
    enriched.append({**row, "booking_suggestion": _suggestion(counter)})
  return enriched


def _suggestion(counter: CounterAccount) -> SkattekontoBookingSuggestion:
  reference, leg = get_bas_reference(counter.account), counter.rot_rut_payout
  suggestion: SkattekontoBookingSuggestion = {
    "account": counter.account,
    "account_name": reference["account_name"] if reference else None,
    "label": counter.label,
  }
  if counter.ore_rounding:
    suggestion["ore_rounding"] = counter.ore_rounding
  if leg:
    suggestion["rot_rut_payout"] = {"request_id": leg["requestId"], "request_name": leg["requestName"], "leg": leg}
  return suggestion
