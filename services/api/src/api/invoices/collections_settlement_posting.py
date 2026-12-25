"""Port of src/lib/collections/settlement-posting.ts: the payout voucher of a collections settlement as a pure plan. Which account
each line books to, whether the lines add up to what was paid out, and which collected payments (step C) the payout settles.
Everything here is a proposal for the accountant's sign-off; nothing is booked by this module.

Amounts arrive in payout terms (Connect reads the provider's own balanced voucher into them): positive, and the kind gives the
direction:

  kind                     voucher line            VAT
  principal                Cr clearing (1689)      none
  interest_to_creditor     Cr 8313                 none
  fee_to_creditor          Cr 3990                 none
  cost_refund_to_creditor  Cr 6062                 none
  agency_commission        Dr 6062 (net)           on the line or a Tax line
  agency_fee_vat           Dr VAT account          is the VAT
  fee_charged_to_creditor  Dr 6062                 on the line or a Tax line
  court_fee                Dr 6062                 none
  supplier_invoice_setoff  Dr 2440                 on the supplier invoice
  excess_direct_payment    Dr 2890                 none
  informational            not booked              n/a
  unknown                  a person picks the account; credit when paid to the company, debit otherwise

Lines the provider keeps out of the payout (in_payout False, such as the payout itself, which the provider's voucher writes as a
debit to the bank) are shown, never booked.

A deducted kind may arrive negative: the provider credits it back, and it books on the credit side (the provider's test payouts of
2026-10-14 carry a VAT pair, +50 and -40). A negative amount of any other kind, and a negative VAT amount, has no confirmed meaning:
a person looks at it.

VAT on the provider's fees: the provider may send it as a line of its own (agency_fee_vat), as the tax amount on the fee line, or
both. When the settlement has a VAT line, the fee lines' tax amount is the same VAT and is not booked again; without one, it is
booked as a debit next to the fee. The VAT account is 2641 only for a VAT-registered company whose provider settlement is a valid VAT
invoice (the catalogue's settlementIsVatInvoice, and the ledger's own acceptance of it); until then a person chooses 2641 or 6062
with the document in view. A company that is not VAT-registered books the VAT as part of the cost, on 6062. A VAT line the payout
carries no fee for (no agency_commission or fee_charged_to_creditor beside it) cannot be checked against its base: a person places
it, whatever the company's VAT registration and the acceptance of the settlement.

Balance: the credits minus the debits of the booked lines equal the amount paid out, to the öre; the payout account takes the debit
for that amount. Per case: the principal lines of each case (or set of merged cases) equal the capital of its booked, not yet paid
out, collected payments, taken in the order they were paid; the clearing account then nets to zero for them.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from api.common.invariants import is_account_number
from api.money import round_ore, sum_ore

type SettlementLineKind = Literal[
  "principal",
  "interest_to_creditor",
  "fee_to_creditor",
  "cost_refund_to_creditor",
  "agency_commission",
  "agency_fee_vat",
  "fee_charged_to_creditor",
  "court_fee",
  "supplier_invoice_setoff",
  "excess_direct_payment",
  "informational",
  "unknown",
]

CREDIT_KINDS = frozenset({"principal", "interest_to_creditor", "fee_to_creditor", "cost_refund_to_creditor"})
"""Kinds whose amount is paid to the company (credit)."""

DEBIT_KINDS = frozenset({"agency_commission", "agency_fee_vat", "fee_charged_to_creditor", "court_fee", "supplier_invoice_setoff", "excess_direct_payment"})
"""Kinds the provider deducts from the payout (debit)."""

VAT_CARRYING_KINDS = frozenset({"agency_commission", "fee_charged_to_creditor"})
"""Kinds whose tax amount is VAT on a fee the provider charges the company."""

SETTLEMENT_KIND_ACCOUNTS: dict[str, str] = {
  "interest_to_creditor": "8313",
  "fee_to_creditor": "3990",
  "cost_refund_to_creditor": "6062",
  "agency_commission": "6062",
  "fee_charged_to_creditor": "6062",
  "court_fee": "6062",
  "supplier_invoice_setoff": "2440",
  "excess_direct_payment": "2890",
}
"""The fixed account per kind; principal and agency_fee_vat are resolved per company."""

SETTLEMENT_INPUT_VAT_ACCOUNT = "2641"
"""Debiterad ingående moms."""
SETTLEMENT_FEE_ACCOUNT = "6062"
"""The cost account the provider's fees book to; also VAT that is not deductible."""

SETTLEMENT_KIND_LABELS_SV: dict[str, str] = {
  "principal": "Inbetalt kapital",
  "interest_to_creditor": "Ränta till borgenären",
  "fee_to_creditor": "Avgift till borgenären",
  "cost_refund_to_creditor": "Återbetald kostnad",
  "agency_commission": "Provision till inkassobolaget",
  "agency_fee_vat": "Moms på inkassobolagets avgifter",
  "fee_charged_to_creditor": "Avgift från inkassobolaget",
  "court_fee": "Avgift till Kronofogden",
  "supplier_invoice_setoff": "Kvittad faktura från inkassobolaget",
  "excess_direct_payment": "Överskjutande direktbetalning",
  "informational": "Information",
  "unknown": "Okänd rad",
}
"""The voucher line texts: the ledger's own label for the kind, never the provider's free text, which can name the debtor and would
then stay in the books for the whole retention period."""


@dataclass(frozen=True, slots=True)
class ChosenAccounts:
  """The accounts a person chose for a line."""

  account: str | None = None
  vat_account: str | None = None


@dataclass(frozen=True, slots=True)
class SettlementLineInput:
  position: int
  kind: str
  in_payout: bool
  recipient: str
  amount: Decimal
  tax_amount: Decimal
  # The cases the line belongs to: its own case, or the cases of the merged invoices it covers.
  case_ids: Sequence[str]
  # Set when a person chose (account_chosen_by).
  chosen: ChosenAccounts | None = None


@dataclass(frozen=True, slots=True)
class CollectedCapitalInput:
  """A collected payment (step C) of one of the settlement's cases."""

  id: str
  case_id: str
  status: str
  capital_paid: Decimal
  paid_at: str
  # The payout that already settled it; None while not paid out.
  settlement_id: str | None


@dataclass(frozen=True, slots=True)
class SettlementPlanInput:
  settlement_id: str
  amount: Decimal
  currency: str
  payment_date: str
  provider_status_ok: bool
  lines: Sequence[SettlementLineInput]
  collected: Sequence[CollectedCapitalInput]
  clearing_account: str
  payout_account: str
  # company_settings.vat_registered (a missing value counts as registered).
  vat_registered: bool
  # The provider settlement is accepted as a valid VAT invoice for the fees it withholds.
  vat_invoice_accepted: bool


type SettlementPlanReason = Literal[
  "provider_status",
  "currency",
  "non_positive_payout",
  "unknown_case",
  "collected_payment_unbooked",
  "case_mismatch",
  "unknown_line",
  "vat_on_line_without_vat",
  "vat_unconfirmed",
  "unbalanced",
]
"""Why a settlement needs a person before it can be booked."""

_REASON_ORDER: tuple[SettlementPlanReason, ...] = (
  "provider_status",
  "currency",
  "non_positive_payout",
  "unknown_case",
  "collected_payment_unbooked",
  "case_mismatch",
  "unknown_line",
  "vat_on_line_without_vat",
  "vat_unconfirmed",
  "unbalanced",
)
"""Order in which a reason is reported when a settlement has several."""


@dataclass(frozen=True, slots=True)
class SettlementPlanIssue:
  reason: SettlementPlanReason
  # The line it concerns; None for the settlement as a whole.
  position: int | None


@dataclass(slots=True)
class SettlementLineAccounts:
  """The account a line books to; None where a person must choose."""

  position: int
  # Whether the line is booked at all (False for lines outside the payout and informational lines).
  booked: bool
  account: str | None = None
  vat_account: str | None = None
  # What the view prefills for a person to confirm (never booked without a choice).
  suggested_account: str | None = None


@dataclass(frozen=True, slots=True)
class WaitsFor:
  position: int
  field: Literal["account", "vatAccount"]


@dataclass(frozen=True, slots=True)
class SettlementDraftRow:
  """A row of the voucher a payout will book, for a payout held only by the accounts a person must choose: the account, or the line
  and field whose choice fills it. The preview shows it with the choice the person makes, live, and as waiting until then."""

  account: str | None
  # The line and the account field a person's choice fills; None when the ledger placed the row.
  waits_for: WaitsFor | None
  debit: Decimal
  credit: Decimal


@dataclass(frozen=True, slots=True)
class SettlementVoucher:
  """The settlement can be booked: the voucher's lines, and the collected payments (step C) the payout settles."""

  lines: list[dict[str, Any]]
  line_accounts: list[SettlementLineAccounts]
  settles: list[str]
  credits: Decimal
  debits: Decimal


@dataclass(frozen=True, slots=True)
class SettlementHeld:
  """The settlement waits for a person.

  `draft` is the voucher with the rows that wait for a person's account marked, when those choices are all that hold the payout (None
  when anything else does). With every choice made it is the voucher this planner books: the same rows, amounts and order."""

  reason: SettlementPlanReason
  issues: list[SettlementPlanIssue]
  line_accounts: list[SettlementLineAccounts]
  details: dict[str, Any]
  draft: list[SettlementDraftRow] | None


type SettlementPlan = SettlementVoucher | SettlementHeld

_ZERO = Decimal(0)


def line_direction(kind: str, recipient: str) -> Literal["credit", "debit"] | None:
  if kind in CREDIT_KINDS:
    return "credit"
  if kind in DEBIT_KINDS:
    return "debit"
  if kind == "unknown":
    return "credit" if recipient == "creditor" else "debit"
  return None


def line_is_booked(kind: str, in_payout: bool) -> bool:
  """Whether a line enters the voucher (in the payout and not informational)."""
  return in_payout and kind != "informational"


def _valid_account(account: str | None) -> str | None:
  return account if is_account_number(account) else None


def resolve_vat_account(chosen: str | None, *, vat_registered: bool, vat_invoice_accepted: bool) -> str | None:
  """The VAT account for the provider's fees, or None when a person must choose. `chosen` is the person's choice for this line, if
  any."""
  if not vat_registered:
    return SETTLEMENT_FEE_ACCOUNT
  return SETTLEMENT_INPUT_VAT_ACCOUNT if vat_invoice_accepted else _valid_account(chosen)


def _voucher_line(account: str, side: str, amount: Decimal, description: str) -> dict[str, Any]:
  return {
    "account_number": account,
    "debit_amount": amount if side == "debit" else _ZERO,
    "credit_amount": amount if side == "credit" else _ZERO,
    "line_description": description,
  }


@dataclass(slots=True)
class _Planner:
  plan: SettlementPlanInput
  has_vat_line: bool
  # A VAT line needs a fee in the same payout to be VAT on; without one only a person places it.
  has_fee_line: bool
  issues: list[SettlementPlanIssue] = field(default_factory=list)
  # How many of the issues a person's account choice settles, and the voucher rows as they stand without those choices.
  waiting: int = 0
  draft_rows: list[SettlementDraftRow] = field(default_factory=list)
  voucher_lines: list[dict[str, Any]] = field(default_factory=list)
  line_accounts: list[SettlementLineAccounts] = field(default_factory=list)
  credits: list[Decimal] = field(default_factory=list)
  debits: list[Decimal] = field(default_factory=list)
  settles: list[str] = field(default_factory=list)
  case_mismatch: list[dict[str, Any]] = field(default_factory=list)

  def issue(self, reason: SettlementPlanReason, position: int | None = None) -> None:
    self.issues.append(SettlementPlanIssue(reason, position))

  def wait_for(self, reason: SettlementPlanReason, position: int) -> None:
    self.issue(reason, position)
    self.waiting += 1

  def _vat_account(self, chosen: str | None) -> str | None:
    return resolve_vat_account(chosen, vat_registered=self.plan.vat_registered, vat_invoice_accepted=self.plan.vat_invoice_accepted)

  def _place(self, line: SettlementLineInput, entry: SettlementLineAccounts) -> None:
    """The line's own account."""
    chosen = line.chosen.account if line.chosen else None
    if line.kind == "principal":
      entry.account = self.plan.clearing_account
    elif line.kind == "agency_fee_vat":
      entry.account = self._vat_account(chosen) if self.has_fee_line else _valid_account(chosen)
      if entry.account is None:
        entry.suggested_account = SETTLEMENT_INPUT_VAT_ACCOUNT if self.plan.vat_registered else SETTLEMENT_FEE_ACCOUNT
        self.wait_for("vat_unconfirmed", line.position)
    else:
      entry.account = _valid_account(chosen) or SETTLEMENT_KIND_ACCOUNTS.get(line.kind)
      if entry.account is None:
        self.wait_for("unknown_line", line.position)

  def _row(self, line: SettlementLineInput, account: str | None, waits: Literal["account", "vatAccount"], side: str, amount: Decimal, text: str) -> None:
    self.draft_rows.append(
      SettlementDraftRow(
        account=account,
        waits_for=None if account else WaitsFor(line.position, waits),
        debit=amount if side == "debit" else _ZERO,
        credit=amount if side == "credit" else _ZERO,
      )
    )
    if account:
      self.voucher_lines.append(_voucher_line(account, side, amount, text))

  def add_line(self, line: SettlementLineInput) -> None:
    entry = SettlementLineAccounts(position=line.position, booked=line_is_booked(line.kind, line.in_payout))
    self.line_accounts.append(entry)
    if not entry.booked:
      return
    amount, tax_amount = round_ore(line.amount), round_ore(line.tax_amount)

    # A VAT amount on a kind that carries no VAT has no place in the voucher.
    if tax_amount != 0 and line.kind not in VAT_CARRYING_KINDS:
      self.issue("vat_on_line_without_vat", line.position)
    self._place(line, entry)

    # VAT on the fee line itself, booked only when the settlement has no VAT line of its own.
    book_line_vat = line.kind in VAT_CARRYING_KINDS and tax_amount != 0 and not self.has_vat_line
    if book_line_vat:
      entry.vat_account = self._vat_account(line.chosen.vat_account if line.chosen else None)
      if entry.vat_account is None:
        entry.suggested_account = SETTLEMENT_INPUT_VAT_ACCOUNT
        self.wait_for("vat_unconfirmed", line.position)

    direction = line_direction(line.kind, line.recipient)
    if direction is None:
      return
    # A deducted kind credited back books on the credit side; any other negative amount, and negative VAT, would flip a direction
    # whose meaning is unconfirmed, so a person looks at it.
    credited_back = amount < 0 and line.kind in DEBIT_KINDS
    if (amount < 0 and not credited_back) or tax_amount < 0:
      self.issue("unknown_line", line.position)
      return
    side = "credit" if credited_back else direction
    side_amount = abs(amount)
    text = SETTLEMENT_KIND_LABELS_SV[line.kind]
    (self.credits if side == "credit" else self.debits).append(side_amount)
    if side_amount > 0:
      self._row(line, entry.account, "account", side, side_amount, text)
    if book_line_vat:
      self.debits.append(tax_amount)
      self._row(line, entry.vat_account, "vatAccount", "debit", tax_amount, f"Moms, {text}")

  def match_cases(self, lines: Sequence[SettlementLineInput]) -> None:
    """Per case: the principal of each case group equals its collected payments not yet paid out."""
    groups: dict[tuple[str, ...], tuple[Decimal, list[int]]] = {}
    for line in lines:
      if line.kind != "principal" or not line_is_booked(line.kind, line.in_payout):
        continue
      if not line.case_ids:
        self.issue("unknown_case", line.position)
        continue
      case_ids = tuple(sorted(set(line.case_ids)))
      principal, positions = groups.get(case_ids, (_ZERO, []))
      groups[case_ids] = (round_ore(principal + round_ore(line.amount)), [*positions, line.position])

    # A collected payment settles one group only: a case that appears both on its own line and inside a merged line must not count
    # its capital twice (the clearing account would be credited for money it never held).
    taken: set[str] = set()
    for case_ids, (principal, positions) in groups.items():
      of_group = [p for p in self.plan.collected if p.case_id in case_ids and p.settlement_id in (None, self.plan.settlement_id)]
      candidates = [p for p in of_group if p.status == "booked" and p.paid_at <= self.plan.payment_date and p.id not in taken]
      matched = _match_collected(principal, candidates)
      if matched is not None:
        taken.update(p.id for p in matched)
        self.settles.extend(p.id for p in matched)
        continue
      unbooked = any(p.status in ("pending", "needs_review") for p in of_group)
      for position in positions:
        self.issue("collected_payment_unbooked" if unbooked else "case_mismatch", position)
      self.case_mismatch.append({"caseIds": list(case_ids), "principal": principal, "available": sum_ore([round_ore(p.capital_paid) for p in candidates])})


def _match_collected(principal: Decimal, candidates: Sequence[CollectedCapitalInput]) -> list[CollectedCapitalInput] | None:
  """The collected payments a group of principal lines settles: the first ones, in payment order, that sum to the principal."""
  total = _ZERO
  taken: list[CollectedCapitalInput] = []
  for payment in sorted(candidates, key=lambda p: (p.paid_at, p.id)):
    if total == principal:
      break
    total = round_ore(total + round_ore(payment.capital_paid))
    taken.append(payment)
  return taken if total == principal and taken else None


def plan_settlement_voucher(plan: SettlementPlanInput) -> SettlementPlan:
  booked_kinds = {line.kind for line in plan.lines if line_is_booked(line.kind, line.in_payout)}
  planner = _Planner(plan, has_vat_line="agency_fee_vat" in booked_kinds, has_fee_line=bool(booked_kinds & VAT_CARRYING_KINDS))
  amount = round_ore(plan.amount)
  if not plan.provider_status_ok:
    planner.issue("provider_status")
  if plan.currency != "SEK":
    planner.issue("currency")
  if amount <= 0:
    planner.issue("non_positive_payout")

  lines = sorted(plan.lines, key=lambda line: line.position)
  for line in lines:
    planner.add_line(line)
  planner.match_cases(lines)

  credit_total, debit_total = sum_ore(planner.credits), sum_ore(planner.debits)
  lines_total = round_ore(credit_total - debit_total)
  if lines_total != amount:
    planner.issue("unbalanced")

  issues = planner.issues
  if issues:
    reasons = {issue.reason for issue in issues}
    details: dict[str, Any] = {"linesTotal": lines_total, "amount": amount, "difference": round_ore(amount - lines_total)}
    if planner.case_mismatch:
      details["caseMismatch"] = planner.case_mismatch
    return SettlementHeld(
      reason=next(reason for reason in _REASON_ORDER if reason in reasons),
      issues=issues,
      line_accounts=planner.line_accounts,
      details=details,
      # Held only by choices a person makes (every issue is one of them): the voucher as it will book.
      draft=[SettlementDraftRow(plan.payout_account, None, amount, _ZERO), *planner.draft_rows] if planner.waiting == len(issues) else None,
    )
  return SettlementVoucher(
    lines=[_voucher_line(plan.payout_account, "debit", amount, "Utbetalning från inkassobolaget"), *planner.voucher_lines],
    line_accounts=planner.line_accounts,
    settles=list(dict.fromkeys(planner.settles)),
    credits=credit_total,
    debits=debit_total,
  )
