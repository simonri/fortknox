"""Which bank row, if any, already paid an underlag: the decision of match on arrival, over rows that nothing else
claims (lib/documents/inbox-bank-match.ts searchProposableBankRows) (port of src/lib/documents/bank-match/decide.ts).

Not a new matcher. The underlag is handed to the bank feed's own supplier-invoice matcher
(lib/invoices/supplier-invoice-matching.ts, findSupplierInvoiceMatch) as if it were a registered invoice, so a pair is
proposed here when the bank feed would have paired the same row with the invoice once registered; the receipt matcher
(lib/documents/core-receipt-matcher.ts) supplies the name agreement and the comparison of amounts in two currencies.
The invoicing and transactions blocks own the first two rules and this block may not import them, so the caller
passes them in (BankMatchRules), as with the reading's PeppolReader.

The levels, never a score:
  exakt  the OCR names the row (the matcher's reference pass) and the amount agrees to the öre in one currency; a
         giro the row carries does not contradict the document's;
  stark  the amount agrees to the öre and the row's payee giro is the document's or its supplier's (the matcher's
         bankgiro pass), or the row's reference or counterparty account is the clearing and account number inside the
         document's Swedish IBAN (a giro by another number); on a day from the payment window's start on, however
         late: the matcher's pass reads no date at all, and an invoice paid weeks after its due date is paid all the
         same. Never before the window: that is the last period's payment to the same giro;
  trolig the amount agrees (to the öre, the matcher's amount-and-date pass; or within the receipt matcher's converted
         tolerance when the row is in another currency), inside the window, and the row names the counterparty or its
         alias; or, in place of the name, the card (below). An invoice paid after its window on the name alone: the
         amount to the öre in one currency, at most LATE_PAYMENT_DAYS after the due date (./facts.ts), and no giro on
         the row that names another payee.
The card the document (or the receipt it came with) says paid it weighs in on the two lower levels (./card-token.ts):
  - the row names that card, and trolig holds to the öre in one currency: stark (the amount, the name, the window and
    the card all agree);
  - the row names that card and the amount agrees to the öre in one currency inside the window, but no name agrees:
    trolig, never higher. A card statement prints the brand the card network knows, not the seller on the document
    ("X CORP. PAID FEATURES K3667" for an invoice from X Internet Unlimited Company), so the card stands in for the
    name; without the name it never reaches stark;
  - the row names another card: another payment, never proposed below exakt.
A card never helps a converted amount (another currency, the tolerance) or a row it does not name: it identifies the
payer's card, not the payee. A receipt is paid the day it is dated: never late.

A late payment (a row after the window) is a claim another open item may hold better: a company that pays the same
amount to the same payee every month pays this month's invoice on a day after last month's window. The caller passes
the other open items the row could pay (BankMatchRival, read as the item itself is read), and a late claim gives the
row up when a rival holds it inside its own window (or by its OCR), at a higher level, or at the same level as near
its own span or nearer; as near means neither gets it, since the date cannot say whose it is. A claim inside the
window is decided as it always was, so a late claim never proposes a row another item proposes too.

A row whose money went the other way (a purchase against money in, a credit note or a refund against money out) is
never a claim, the item's or a rival's (lib/documents/underlag-bank-candidates.ts bankAmountGoesTheWay).

Among rows at the best level the one nearest the issue-to-due span wins; a tie the date cannot break proposes
nothing, since a proposal is a claim about one row. Two rows the OCR names (a payment made twice) give the first.
Pure: no client, no I/O. Rows are ProposableBankRow mappings (the transactions columns the search reads). The amounts
are compared on the doubles the TS held (`to_double`), as the matchers it reuses compare them.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from api.common.dates import days_between_iso
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.documents.bank_match.card_token import card_evidence
from api.documents.bank_match.facts import BankMatchFacts, PaymentWindow, payment_window, window_due_date
from api.documents.core_receipt_matcher import CONVERTED_AMOUNT_TOLERANCE_PERCENT, amount_variance_for_match, calculate_merchant_similarity
from api.documents.inbox_bank_match import BankMatchBasis, BankMatchEvidenceLevel
from api.documents.underlag_bank_candidates import bank_amount_goes_the_way
from api.money import Number, to_double

type ProposableBankRow = Mapping[str, Any]


@dataclass(frozen=True)
class BankMatchRules:
  """The rules this block reuses from the blocks that own them; the caller passes them in."""

  # lib/invoices/supplier-invoice-matching.ts findSupplierInvoiceMatch: the bank feed's passes for every new debit.
  match_supplier_invoice: Callable[[Mapping[str, Any], list[Mapping[str, Any]]], Mapping[str, Any] | None]
  # lib/transactions/giro-counterparty.ts counterpartyGiroDigits: the giro numbers a bank row names its counterparty by.
  counterparty_giro_digits: Callable[[Mapping[str, Any]], list[str]]
  # lib/transactions/giro-counterparty.ts giroKey: a giro number as digits without leading zeros.
  giro_key: Callable[[str | None], str]


class BankMatchDecision(TypedDict):
  transaction_id: str
  basis: BankMatchBasis
  evidence_level: BankMatchEvidenceLevel


class BankMatchRival(TypedDict):
  """Another open item a bank row could pay, as it reads: what a late claim on the row is weighed against."""

  facts: BankMatchFacts
  # Its amount in kronor, as its own check computes it (decide_bank_match's `amount_sek`).
  amount_sek: Number | None


# Name agreement for trolig: substring, token-subset or near-identical names (the receipt matcher's scale).
NAME_AGREEMENT = 0.8

_LEVEL_RANK: dict[BankMatchEvidenceLevel, int] = {"exakt": 3, "stark": 2, "trolig": 1}


@dataclass
class _Scored:
  row: ProposableBankRow
  level: BankMatchEvidenceLevel
  basis: BankMatchBasis
  # Days outside the issue-to-due span; 0 inside it.
  distance: int | float
  # After the payment window: a late payment, which a rival may hold better. Never for exakt.
  late: bool


def _row_currency(row: ProposableBankRow) -> str:
  return (row.get("currency") or "SEK").upper()


def _as_registered_invoice(facts: BankMatchFacts, amount_sek: Number | None, with_reference: bool) -> dict[str, Any]:
  """The underlag as the supplier-invoice matcher reads a registered invoice: its amount as the remainder, its OCR,
  its dates (the due date the window implies), its giro and its supplier."""
  return {
    "id": "inbox-item",
    "status": "registered",
    "total": facts["amount"],
    "remaining_amount": facts["amount"],
    "currency": facts["currency"],
    "total_sek": amount_sek,
    "exchange_rate": None,
    "payment_reference": facts["reference"] if with_reference else None,
    "invoice_date": facts["issue_date"],
    "due_date": window_due_date(facts),
    "payee_bankgiro": facts["bankgiro"],
    "payee_plusgiro": facts["plusgiro"],
    "supplier": {
      "name": facts["names"][0] if facts["names"] else None,
      "bankgiro": facts["supplier_bankgiro"],
      "plusgiro": facts["supplier_plusgiro"],
    },
  }


def _same_amount(facts: BankMatchFacts, row: ProposableBankRow) -> bool:
  """The same amount in the same currency, to the half öre (the matcher's own equality)."""
  return _row_currency(row) == facts["currency"] and abs(abs(to_double(row["amount"])) - to_double(facts["amount"])) < 0.005


def _giro_contradicts(facts: BankMatchFacts, row: ProposableBankRow, rules: BankMatchRules) -> bool:
  """The row names a payee giro and the document names others, none of them the row's."""
  row_giros = rules.counterparty_giro_digits(row)
  if len(row_giros) == 0:
    return False
  document_giros = [
    giro for giro in (rules.giro_key(g) for g in (facts["bankgiro"], facts["plusgiro"], facts["supplier_bankgiro"], facts["supplier_plusgiro"])) if giro != ""
  ]
  if len(document_giros) == 0:
    return False
  return not any(giro in row_giros for giro in document_giros)


_SPACES = js_re(r"\s+", "g")
_SWEDISH_IBAN = js_re(r"^SE\d{22}$")
_LEADING_ZEROS = js_re(r"^0+")
_ACCOUNT_TEXT = js_re(r"^[\d\s-]+$")
_NON_DIGITS = js_re(r"\D", "g")


def _swedish_account_in_iban(iban: str | None) -> str | None:
  """The clearing and account number inside a Swedish IBAN: SE, two check digits, the bank's three-digit code, then
  seventeen digits that hold the clearing and account number padded with zeros. None for any other IBAN, and for an
  account part under ten digits: a bank whose IBAN leaves the clearing out (Handelsbanken's) never agrees, rather than
  agreeing wrongly."""
  compact = _SPACES.sub("", iban or "").upper()
  if not _SWEDISH_IBAN.search(compact):
    return None
  account = _LEADING_ZEROS.sub("", compact[7:], count=1)
  return account if len(account) >= 10 else None


def _account_agrees(facts: BankMatchFacts, row: ProposableBankRow) -> bool:
  """The row pays the document's bank account: its reference or counterparty account is, digit for digit, the
  clearing and account number inside the IBAN the document asks to be paid to. A giro agreement by another number, so
  it counts as one."""
  account = _swedish_account_in_iban(facts.get("iban"))
  if not account:
    return False
  for value in (row.get("reference"), row.get("counterparty_account")):
    text = js_trim(value or "")
    if _ACCOUNT_TEXT.search(text) and _LEADING_ZEROS.sub("", _NON_DIGITS.sub("", text), count=1) == account:
      return True
  return False


def _row_texts(row: ProposableBankRow) -> list[str]:
  """What the bank row says about itself in words: the merchant and the bank's texts."""
  return [t for t in (row.get("merchant_name"), row.get("description"), row.get("original_description")) if t and js_trim(t) != ""]


def _name_agrees(facts: BankMatchFacts, row: ProposableBankRow) -> bool:
  """The row names the counterparty, or its alias on the supplier card."""
  texts = _row_texts(row)
  return any(calculate_merchant_similarity(name, t) >= NAME_AGREEMENT for name in facts["names"] for t in texts)


def _distance_from_core(date: str, core_start: str, core_end: str) -> int | float:
  if date < core_start:
    return days_between_iso(date, core_start)
  if date > core_end:
    return days_between_iso(core_end, date)
  return 0


def _late_by_name(facts: BankMatchFacts, row: ProposableBankRow, rules: BankMatchRules, window: PaymentWindow, distance: int | float) -> _Scored | None:
  """An invoice paid after its window on the name alone: the amount to the öre in one currency, at most
  LATE_PAYMENT_DAYS after the due date, and no giro on the row that names another payee. Trolig, never more; never on
  the card alone (a card pays at the purchase) or on a converted amount (a rate's tolerance weeks later is no
  agreement)."""
  if row["date"] > window["late_end"]:
    return None
  if not _same_amount(facts, row) or not _name_agrees(facts, row) or _giro_contradicts(facts, row, rules):
    return None
  return _Scored(row, "trolig", "rule_amount_date", distance, True)


def _match_method(match: Mapping[str, Any] | None) -> str | None:
  return match.get("matchMethod") if match is not None else None


def _score_row(facts: BankMatchFacts, row: ProposableBankRow, rules: BankMatchRules, amount_sek: Number | None) -> _Scored | None:
  # Money that went the other way is never this document's payment, for the item or for a rival weighed against it:
  # the search reads rows by sign, but a rival is scored on the item's rows (crm#1779).
  if not bank_amount_goes_the_way(row["amount"], facts["direction"]):
    return None
  window = payment_window(facts)
  distance = _distance_from_core(row["date"], window["core_start"], window["core_end"]) if window else 0

  if facts["reference"]:
    named = rules.match_supplier_invoice(row, [_as_registered_invoice(facts, amount_sek, True)])
    if _match_method(named) == "payment_reference" and _same_amount(facts, row) and not _giro_contradicts(facts, row, rules):
      return _Scored(row, "exakt", "rule_ocr_reference", distance, False)

  # Nothing before the window (the last period's payment to the same payee), and a receipt is paid the day it is
  # dated, never late.
  if window is None or row["date"] < window["start"]:
    return None
  late = row["date"] > window["end"]
  if late and facts["kind"] == "receipt":
    return None
  # Another card paid this row: another payment, whatever else agrees.
  card = card_evidence(facts.get("card_last4"), _row_texts(row))
  if card == "contradicts":
    return None
  plain = rules.match_supplier_invoice(row, [_as_registered_invoice(facts, amount_sek, False)])
  # The amount and the payee's giro (or bank account): the matcher's pass reads no date, so neither does this, however
  # late.
  if _match_method(plain) == "amount_bankgiro" or (_same_amount(facts, row) and _account_agrees(facts, row)):
    return _Scored(row, "stark", "rule_counterparty", distance, late)
  if late:
    return _late_by_name(facts, row, rules, window, distance)
  if not _name_agrees(facts, row):
    # The card in place of the name: the row names the card the document says paid it, the same amount to the öre in
    # one currency, inside the window. Trolig at most: the card names the payer, the name would name the payee.
    if card == "agrees" and _same_amount(facts, row):
      return _Scored(row, "trolig", "rule_amount_date", distance, False)
    return None
  if _match_method(plain) == "amount_date":
    # The card the document says paid it is the row's: amount, name, window and card agree.
    level: BankMatchEvidenceLevel = "stark" if card == "agrees" and _same_amount(facts, row) else "trolig"
    return _Scored(row, level, "rule_amount_date", distance, False)

  # Another currency: the receipt matcher's comparison through kronor, with its tolerance for a card issuer's rate
  # beside Riksbanken's.
  currency = _row_currency(row)
  if currency != facts["currency"] and amount_sek is not None:
    row_sek = resolve_sek_amount_or_null(row["amount"], row.get("amount_sek"), currency, row.get("exchange_rate"))
    if row_sek is None:
      return None
    variance = amount_variance_for_match(facts["amount"], facts["currency"], amount_sek, row["amount"], currency, row_sek)
    if variance is not None and variance <= CONVERTED_AMOUNT_TOLERANCE_PERCENT:
      return _Scored(row, "trolig", "rule_amount_date", distance, False)
  return None


def _score_rows(facts: BankMatchFacts, rows: Sequence[ProposableBankRow], rules: BankMatchRules, amount_sek: Number | None) -> list[_Scored]:
  return [s for s in (_score_row(facts, row, rules, amount_sek) for row in rows) if s is not None]


def _yields_to(claim: _Scored, rival: _Scored | None) -> bool:
  """Whether a late claim gives its row up to a rival's claim on the same row: the rival holds it inside its window or
  by its OCR, at a higher level, or at the same level as near its own span or nearer (as near: neither)."""
  if rival is None:
    return False
  if not rival.late:
    return True
  mine = _LEVEL_RANK[claim.level]
  theirs = _LEVEL_RANK[rival.level]
  return theirs > mine or (theirs == mine and rival.distance <= claim.distance)


class BankRowClaims(TypedDict):
  """What the underlag could claim among `rows`, before any rival is weighed."""

  # Every row it could be paid by: another item's standing proposal of one of them may no longer stand once this item
  # arrives or reads differently.
  claimable: list[ProposableBankRow]
  # The late claims that could change the answer, whose rivals must be read before deciding. Empty when a claim inside
  # the window (or the OCR) outranks every late one: a higher level, or the same level and nearer.
  contested: list[ProposableBankRow]


def bank_row_claims(facts: BankMatchFacts, rows: Sequence[ProposableBankRow], rules: BankMatchRules, amount_sek: Number | None) -> BankRowClaims:
  scored = _score_rows(facts, rows, rules, amount_sek)
  settled = [s for s in scored if not s.late]

  def outranked(late: _Scored) -> bool:
    return any(_LEVEL_RANK[s.level] > _LEVEL_RANK[late.level] or (s.level == late.level and s.distance < late.distance) for s in settled)

  return {
    "claimable": [s.row for s in scored],
    "contested": [s.row for s in scored if s.late and not outranked(s)],
  }


def decide_bank_match(
  facts: BankMatchFacts,
  rows: Sequence[ProposableBankRow],
  rules: BankMatchRules,
  amount_sek: Number | None,
  rivals: Sequence[BankMatchRival] = (),
) -> BankMatchDecision | None:
  """The bank row that already paid the underlag, or None.

  `amount_sek`: the underlag's amount in kronor (itself for a kronor document, through Riksbanken's rate otherwise),
  or None when no rate could be had: then a row in another currency is never proposed.

  `rivals`: the other open items the rows could pay (bank_row_claims says when they are needed). A late claim a rival
  holds better is never proposed."""
  scored = [
    s
    for s in _score_rows(facts, rows, rules, amount_sek)
    if not s.late or not any(_yields_to(s, _score_row(rival["facts"], s.row, rules, rival["amount_sek"])) for rival in rivals)
  ]
  if len(scored) == 0:
    return None
  best = max(_LEVEL_RANK[s.level] for s in scored)
  top = [s for s in scored if _LEVEL_RANK[s.level] == best]
  # ISO dates and row ids: localeCompare orders them as the plain string compare does.
  if top[0].level == "exakt":
    top.sort(key=lambda s: (s.row["date"], s.row["id"]))
  else:
    top.sort(key=lambda s: (s.distance, s.row["date"], s.row["id"]))
  first = top[0]
  second = top[1] if len(top) > 1 else None
  if first.level != "exakt" and second is not None and second.distance == first.distance:
    return None
  return {"transaction_id": first.row["id"], "basis": first.basis, "evidence_level": first.level}
