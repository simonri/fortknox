"""Attaching Bankgirot's deposit specification (a BG Max file) to the bank rows that are the deposits, crm#1170 (port of
src/lib/import/bgmax/attach.ts).

A bank feed shows a bankgiro deposit as one row with no payer and no OCR ("Bankgiro inbetalning", "BG 123-4567 00012"). Each
deposit in the BG Max file (api.sie.bgmax.parser) is exactly one such row: the same receiving bankgiro, the same total, booked
on Bankgirot's payment date. Its payments become the row's split (bank_transaction_parts) through the one split write path
(apply_transaction_split), so every payment gets the open customer invoice its OCR, invoice number or payer names, and a row
whose payments all resolved is offered to the batch allocation in one go, exactly as an Open Payments split is.

The file never creates a bank row and never changes one's amount, date or text: a deposit with no stored row stays out and is
reported, and the same file uploaded again after the next bank sync attaches it. A re-import is idempotent: a split always
replaces the row's previous one.

Which row is the deposit, in order of evidence:
  - the amount is the deposit's to the öre, the currency the deposit's;
  - the row is a Bankgirot deposit: read_giro_counterparty reads it as a deposit through the file's own bankgiro, or its text
    says bankgiro ("Bankgiro inbetalning", "BANKGIRO INBET", "Insättning Bankgirot") or Autogiro (an Autogiro deposit is
    credited through the same bankgiro) without naming another giro; a row read as another bankgiro is never it;
  - the booking date is the payment date, or within DATE_WINDOW_DAYS of it;
  - the deposit serial number, when the bank prints it on the row, equals the file's.
The closest row wins. Rows that are equally close are told apart by what they say themselves: a row that carries a reference
of the deposit, or names one of its payers, is it. When they say nothing that tells them apart, they are paired in order with
the deposits they equally fit, but only when there are no more of them than of those deposits; otherwise the deposits are left
ambiguous and nothing is written.

The bank's own notification of incoming payments (camt.054, api.sie.camt054.parser, crm#1883) brings the same thing by the
same road: each booked credit entry is a deposit with its payments. An entry is the booking itself, on the account the
notification names, so it is stricter on the date and has one more piece of evidence and one more refusal:
  - the row is dated the entry's booking date or its value date; the window is for Bankgirot's payment date, which a bank may
    book later;
  - a row on that account is the entry even when its text says nothing of bankgiro (the notification may name no bankgiro);
  - a row on another account is never it.

A deposit is the BG Max parser's, whose `bankgiro` may be None for a camt.054 entry, with up to three more keys: `booked`
(True for an entry of the bank's own notification, whose `date` is the day the bank booked the row), `value_date`, and
`account` (the bank account the source says it was booked on, {iban, clearing, account_number})."""

import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.cash_accounts.file_account import is_file_account
from api.common.js_regex import js_re
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.invoices import customer_payment_auto_book as auto_book
from api.invoices import invoice_matching
from api.invoices.match_log import log_match_event
from api.transactions.external_id import amount_to_ore
from api.transactions.giro_counterparty import GiroRegister, OwnGiro, giro_key, read_giro_counterparty
from api.transactions.giro_register import load_giro_register
from api.transactions.parts_apply import apply_transaction_split

DATE_WINDOW_DAYS = 3
"""How far a bank's booking date may sit from Bankgirot's payment date (a weekend, a late booking)."""

type Deposit = Mapping[str, Any]
type DepositRow = Mapping[str, Any]
type AccountIds = AbstractSet[str] | None
"""The cash accounts that are the account the source names; None when it names none, or none of the company's is it."""


@dataclass(frozen=True, slots=True)
class DepositMatch:
  status: Literal["matched", "no_row", "ambiguous"]
  row: DepositRow | None = None
  candidates: int = 0


_NO_ROW = DepositMatch("no_row")


def payment_to_part(payment: Mapping[str, Any], currency: str) -> dict[str, Any]:
  """paymentToPart: one payment of the file as a part of the row's split."""
  return {
    "amount": payment["amount"],
    "currency": currency,
    "counterparty_name": payment["payer_name"],
    "counterparty_org_number": payment["payer_org_number"],
    "counterparty_account": payment["payer_bankgiro"],
    "reference": payment["reference"],
    # Further OCR references Bankgirot found for the payment: the payer named these invoices too.
    "invoice_numbers": [reference for reference in payment["extra_references"] if reference != payment["reference"]],
    "message": payment["message"],
    "provider_part_id": payment["bgc_serial"],
  }


# Which row is the deposit (pure).

_BANKGIRO_WORDING = js_re(r"bank\s*giro|\bbg\b|bggirering|^bi\s+\d|autogiro", "i")
"""The bank's own words for a bankgiro deposit, where it prints no number or names the payer."""
_PRINTED_SERIAL = re.compile(r"(?<![0-9-])([0-9]{5})(?![0-9-])")
_NON_DIGIT = re.compile(r"[^0-9]")
_MIN_REFERENCE_DIGITS = 4
"""Fewest digits a reference must carry to be told from a date, a count or an amount in a row's text."""

# Read as a deposit through the file's bankgiro; says bankgiro and names no other giro; a row on the account the source names,
# booked on the deposit's booking or value date.
_GIRO, _WORDED, _ACCOUNT = range(3)

type _Rank = tuple[int, int, int]
"""Lower is better: the serial on the row, then the date distance, then the giro read off the row."""


@dataclass(frozen=True, slots=True)
class _Candidate:
  row: DepositRow
  rank: _Rank


def _bank_text(row: DepositRow) -> str:
  return js_trim(row.get("original_description") or row.get("description") or "")


def _evidence(row: DepositRow, deposit: Deposit, register: GiroRegister, account_ids: AccountIds) -> int | None:
  cash_account = row.get("cash_account_id")
  on_account = account_ids is not None and cash_account is not None and cash_account in account_ids
  # The source says where the deposit was booked: a row on another account is not it.
  if account_ids is not None and cash_account is not None and not on_account:
    return None

  reading = read_giro_counterparty(row, register)
  if reading:
    if not isinstance(reading, OwnGiro) or reading.kind != "own_deposit":
      return None
    if deposit["bankgiro"]:
      return _GIRO if giro_key(reading.giro) == giro_key(deposit["bankgiro"]) else None
    # The source names no bankgiro: the row is a deposit through one of the company's own.
    return _WORDED
  if _BANKGIRO_WORDING.search(_bank_text(row)):
    return _WORDED
  return _ACCOUNT if on_account and row["date"] in (deposit["date"], deposit.get("value_date")) else None


def _serial_on_row(row: DepositRow, serial: str | None) -> bool:
  """The deposit serial number printed on the row ("BG 123-4567 00012"), when one equals the file's."""
  return bool(serial) and any(int(printed) == int(serial or 0) for printed in _PRINTED_SERIAL.findall(_bank_text(row)))


def _candidates(deposit: Deposit, rows: Sequence[DepositRow], register: GiroRegister, account_ids: AccountIds) -> list[_Candidate]:
  ore = amount_to_ore(deposit["amount"])
  day = date.fromisoformat(deposit["date"])
  found: list[_Candidate] = []
  for row in rows:
    if amount_to_ore(row["amount"]) != ore or (row["currency"] and row["currency"].upper() != deposit["currency"]):
      continue
    distance = abs((date.fromisoformat(row["date"]) - day).days)
    dated = distance == 0 or row["date"] == deposit.get("value_date") if deposit.get("booked") else distance <= DATE_WINDOW_DAYS
    if not dated:
      continue
    evidence = _evidence(row, deposit, register, account_ids)
    if evidence is not None:
      found.append(_Candidate(row, (0 if _serial_on_row(row, deposit["serial"]) else 1, distance, evidence)))
  return sorted(found, key=lambda c: (c.rank, c.row["date"], c.row["id"]))


def _digits_of(value: str | None) -> str:
  return _NON_DIGIT.sub("", value or "")


def _agreement(row: DepositRow, deposit: Deposit) -> int:
  """How well a row's own details agree with a deposit's payments: 2 when the row carries a reference of the deposit (as its
  reference, or as a number of its own in its text), 1 when its text names one of the payers, 0 when it says neither. A
  preference between rows that fit equally well: never evidence on its own, and never a refusal, because a bank may print its
  own id where the payer's reference would be."""
  words = f"{_bank_text(row)} {row.get('merchant_name') or ''}".lower()
  row_reference = _digits_of(row.get("reference"))
  score = 0
  for payment in deposit["payments"]:
    references = [digits for r in (payment["reference"], *payment["extra_references"]) if len(digits := _digits_of(r)) >= _MIN_REFERENCE_DIGITS]
    if any(r == row_reference or re.search(f"(?<![0-9]){r}(?![0-9])", words) for r in references):
      return 2
    payer = js_trim(payment["payer_name"] or "").lower()
    if len(payer) >= 4 and payer in words:
      score = 1
  return score


def _own_words(row: DepositRow) -> str:
  """What a row says of itself, for telling rows apart."""
  return "|".join((_bank_text(row), row.get("merchant_name") or "", _digits_of(row.get("reference")), row.get("counterparty_account") or "")).lower()


def _pair_tier(group: Sequence[Deposit], tier: Sequence[DepositRow]) -> tuple[list[DepositRow | None], int]:
  """Which row of a tier each deposit of a group takes. The rows fit every deposit of the group equally well by evidence, so
  what tells them apart is what they say themselves: a row that agrees with a deposit goes to it. The rows left over are paired
  in order with the deposits left over only when they say the same thing and are no more than those deposits; then nothing
  distinguishes them and each is one of the deposits. Otherwise the deposits left over are ambiguous between that many rows."""
  rows: list[DepositRow | None] = [None] * len(group)
  used: set[int] = set()
  scored = [(-_agreement(row, deposit), d, r) for d, deposit in enumerate(group) for r, row in enumerate(tier)]
  for _, d, r in sorted(pair for pair in scored if pair[0]):
    if rows[d] is None and r not in used:
      rows[d] = tier[r]
      used.add(r)

  rest_rows = [row for r, row in enumerate(tier) if r not in used]
  rest_deposits = [d for d, row in enumerate(rows) if row is None]
  if not rest_rows or not rest_deposits:
    return rows, 0
  if len(rest_rows) > len(rest_deposits) or len({_own_words(row) for row in rest_rows}) > 1:
    return rows, len(rest_rows)
  for d, row in zip(rest_deposits, rest_rows, strict=False):
    rows[d] = row
  return rows, 0


def match_deposits_to_rows(
  deposits: Sequence[Deposit], rows: Sequence[DepositRow], register: GiroRegister, accounts: Sequence[AccountIds] | None = None
) -> list[DepositMatch]:
  """matchDepositsToRows: the bank row of each deposit, in the deposits' order. Deposits that look the same (date, value date,
  amount, bankgiro, serial and account) share their candidate rows and are paired with them by _pair_tier. The deposit whose
  closest row is closest claims first, and between equals the one with the fewest rows to choose from, so a deposit whose own
  row has not synced never takes a neighbour's row the neighbour fits better, and a deposit with one possible row is not left
  without it by one that has two. `accounts` holds, per deposit, the cash accounts that are the account its source names."""
  ids = accounts or [None] * len(deposits)
  results = [_NO_ROW] * len(deposits)
  candidates = [_candidates(deposit, rows, register, account) for deposit, account in zip(deposits, ids, strict=True)]
  groups: dict[tuple[Any, ...], list[int]] = {}
  for index, d in enumerate(deposits):
    account = tuple(sorted(ids[index] or ()))
    key = (d["date"], d.get("value_date"), amount_to_ore(d["amount"]), d["currency"], giro_key(d["bankgiro"]), d["serial"], account)
    groups.setdefault(key, []).append(index)
  pending = list(groups.values())
  taken: set[str] = set()

  def free(group: Sequence[int]) -> list[_Candidate]:
    return [c for c in candidates[group[0]] if c.row["id"] not in taken]

  while True:
    choices = [(open_[0].rank, len(open_), at) for at, group in enumerate(pending) if (open_ := free(group))]
    if not choices:
      return results  # every remaining deposit: no free row
    best_rank, _, best = min(choices)
    group = pending[best]
    paired, unresolved = _pair_tier([deposits[index] for index in group], [c.row for c in free(group) if c.rank == best_rank])
    waiting: list[int] = []
    for index, row in zip(group, paired, strict=True):
      if row is not None:
        results[index] = DepositMatch("matched", row)
        taken.add(row["id"])
      elif unresolved:
        results[index] = DepositMatch("ambiguous", candidates=unresolved)
      else:
        waiting.append(index)  # no row of this tier is left for it: a later tier may hold one
    pending[best : best + 1] = [waiting] if waiting else []


# Attaching.

_ROWS = text("""
  SELECT id, date, amount, currency, cash_account_id, description, original_description, merchant_name, counterparty_account,
         reference, journal_entry_id, invoice_id, supplier_invoice_id, is_ignored, potential_invoice_id,
         potential_journal_entry_id, potential_match_method
    FROM transactions
   WHERE company_id = CAST(:c AS uuid) AND amount > 0 AND date BETWEEN :start AND :end AND amount = ANY(CAST(:amounts AS numeric[]))
   ORDER BY id
""")
_CASH_ACCOUNTS = text("SELECT id, iban, bban, clearing_number, account_number, currency FROM cash_accounts WHERE company_id = CAST(:c AS uuid)")
_HINT = text("UPDATE transactions SET potential_invoice_id = CAST(:i AS uuid) WHERE id = CAST(:t AS uuid) AND company_id = CAST(:c AS uuid)")


async def _load_deposit_rows(session: AsyncSession, company_id: UUID, deposits: Sequence[Deposit]) -> list[dict[str, Any]]:
  """The company's incoming rows that could be one of the deposits: amounts in the file, dates in its window."""
  if not deposits:
    return []
  # A notification's entry may sit on its value date, which can lie outside the window around its booking date.
  dates = [date.fromisoformat(day) for d in deposits for day in (d["date"], d.get("value_date")) if day]
  window = timedelta(days=DATE_WINDOW_DAYS)
  amounts = list({Decimal(str(d["amount"])) for d in deposits})
  found = await session.execute(_ROWS, {"c": str(company_id), "start": min(dates) - window, "end": max(dates) + window, "amounts": amounts})
  return [pg_row(row) for row in found.mappings()]


async def _deposit_accounts(session: AsyncSession, company_id: UUID, deposits: Sequence[Deposit]) -> list[AccountIds]:
  """Per deposit, the cash accounts that are the account its source names (one rule for "this file is that account":
  is_file_account), or None. Read only when a deposit names an account, so a BG Max file costs no extra query."""
  if not any(d.get("account") for d in deposits):
    return [None] * len(deposits)
  cash_accounts = [pg_row(row) for row in (await session.execute(_CASH_ACCOUNTS, {"c": str(company_id)})).mappings()]

  def named_by(deposit: Deposit) -> AccountIds:
    identity = deposit.get("account")
    if not identity:
      return None
    in_currency = (row for row in cash_accounts if not row["currency"] or row["currency"].upper() == deposit["currency"])
    return {row["id"] for row in in_currency if is_file_account(identity, row)} or None

  return [named_by(deposit) for deposit in deposits]


class _Attaching:
  """The writes of one file."""

  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID, source: str, invoices: Sequence[Mapping[str, Any]], *, books: bool) -> None:
    self.session, self.company_id, self.user_id, self.source = session, company_id, user_id, source
    self.invoices, self.books = invoices, books
    self.log = create_logger("import/deposit-specification", {"companyId": str(company_id)})
    # An invoice is offered to one payment of the file, never two.
    self.claimed: set[str] = set()
    self.ready_rows = self.booked_rows = 0

  async def attach(self, row: DepositRow, deposit: Deposit) -> int:
    """Write the row's split; the number of payments that got an open customer invoice suggested."""
    parts = [payment_to_part(payment, deposit["currency"]) for payment in deposit["payments"]]
    open_ = not (row["journal_entry_id"] or row["invoice_id"] or row["supplier_invoice_id"] or row["is_ignored"])
    pools = {"customerInvoices": self.invoices, "supplierInvoices": [], "excludeInvoiceIds": self.claimed} if open_ else None
    split = await apply_transaction_split(self.session, {"companyId": self.company_id, "userId": self.user_id, "tx": row, "parts": parts, "pools": pools})
    suggestions = split["suggestions"] or []
    suggested = [str(s["suggested_invoice_id"]) for s in suggestions if s["suggested_invoice_id"]]
    self.claimed.update(suggested)

    if split["complete"]:
      if await self._book_split(row, parts, suggestions):
        self.booked_rows += 1
      else:
        self.ready_rows += 1
    elif len(suggestions) == 1 and suggested and amount_to_ore(parts[0]["amount"]) == amount_to_ore(row["amount"]):
      await self._settle_one(row, parts[0], suggested[0], suggestions[0]["suggestion_reason"])
    return len(suggested)

  async def _book_split(self, row: DepositRow, parts: Sequence[Mapping[str, Any]], suggestions: Sequence[Mapping[str, Any]]) -> bool:
    allocations = auto_book.exact_reference_split_allocations(parts, suggestions, self.invoices) if self.books else None
    if not allocations:
      return False
    ctx = {"session": self.session, "company_id": self.company_id, "user_id": self.user_id, "log": self.log}
    return (await auto_book.auto_book_split_deposit(ctx, row["id"], allocations))["ok"]

  async def _settle_one(self, row: DepositRow, part: Mapping[str, Any], invoice_id: str, reason: str | None) -> None:
    """One payment that settles one invoice: the row's own one-click match, the hint ingest gives a row whose reference names
    the invoice. A hint or voucher suggestion the row already carries stands."""
    if self.books:
      named = auto_book.invoice_named_exactly(part["reference"], part["currency"], self.invoices)
      if named and str(named["id"]) == invoice_id:
        booked = await auto_book.auto_book_customer_payment(self.session, self.company_id, self.user_id, self.log, row, {"id": invoice_id})
        if booked["ok"]:
          self.booked_rows += 1
          return
    if row["potential_invoice_id"] == invoice_id:
      self.ready_rows += 1  # the same file again: the hint is already there
    elif not row["potential_invoice_id"] and not row["potential_journal_entry_id"]:
      await self.session.execute(_HINT, {"i": invoice_id, "t": row["id"], "c": str(self.company_id)})
      await log_match_event(
        self.session, self.user_id, row["id"], "auto_suggested", {"invoiceId": invoice_id, "matchMethod": f"{self.source}_{reason or 'reference'}"}
      )
      self.ready_rows += 1


async def attach_bg_max_deposits(
  session: AsyncSession, *, company_id: UUID, user_id: UUID, deposits: Sequence[Deposit], apply: bool, source: Literal["bgmax", "camt054"] = "bgmax"
) -> dict[str, Any]:
  """attachBgMaxDeposits: match each deposit to its bank row and, with `apply`, write the row's split with the invoice
  suggestions. A payment that names its invoice by OCR books on upload where the company asked for it. A refused write fails the
  call: the person sees it and can upload again.

  Answers the AttachSummary: `applied`, the counts `deposits`, `payments`, `matched_deposits`, `matched_payments`, `no_row`,
  `ambiguous`, and of an applied file `suggested_payments`, `ready_rows` (every payment resolved: one batch allocation or one
  single match away) and `booked_rows` (booked against their invoices, not counted as ready), with `outcomes`, one per deposit:
  {date, amount, bankgiro, payments, status, transaction_id, suggested}."""
  rows = await _load_deposit_rows(session, company_id, deposits)
  register = await load_giro_register(session, company_id)
  matches = match_deposits_to_rows(deposits, rows, register, await _deposit_accounts(session, company_id, deposits))

  attaching: _Attaching | None = None
  if apply and any(match.row for match in matches):
    pool = await invoice_matching.load_invoice_match_pool(session, company_id)
    books = await auto_book.read_customer_payment_auto_book(session, company_id)
    attaching = _Attaching(session, company_id, user_id, source, pool["invoices"], books=books)

  outcomes = [
    {
      "date": deposit["date"],
      "amount": deposit["amount"],
      "bankgiro": deposit["bankgiro"],
      "payments": len(deposit["payments"]),
      "status": match.status,
      "transaction_id": match.row["id"] if match.row else None,
      "suggested": await attaching.attach(match.row, deposit) if attaching and match.row else 0,
    }
    for deposit, match in zip(deposits, matches, strict=True)
  ]
  matched = [outcome for outcome in outcomes if outcome["status"] == "matched"]
  return {
    "applied": apply,
    "deposits": len(outcomes),
    "payments": sum(outcome["payments"] for outcome in outcomes),
    "matched_deposits": len(matched),
    "matched_payments": sum(outcome["payments"] for outcome in matched),
    "suggested_payments": sum(outcome["suggested"] for outcome in outcomes),
    "ready_rows": attaching.ready_rows if attaching else 0,
    "booked_rows": attaching.booked_rows if attaching else 0,
    "no_row": sum(outcome["status"] == "no_row" for outcome in outcomes),
    "ambiguous": sum(outcome["status"] == "ambiguous" for outcome in outcomes),
    "outcomes": outcomes,
  }
