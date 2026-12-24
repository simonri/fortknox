"""Which bank payment order a debit in the bank feed is the debit of (port of src/lib/payments/orders/debit-match.ts, ported early
by banking.delta.18).

Pure: the callers (the ingest pass and the status sync's sweep) load the open orders and the debit rows, this module only decides.
The decision books money (settle_order_with_debit), so the rules are narrow and ordered:

  (a) the debit carries the order's end-to-end id, compared without regard to case: the bank itself names the payment. 0.99.
  (b) otherwise the debit must move exactly the order's amount in the order's currency, from the order's account (a debit the feed
      could not bind to an account may still match), on a day in [requested_execution_date - 1, requested_execution_date + 3] by
      its booking date or its value date. Exactly one such order: 0.95. Payee evidence raises that to 0.98 and decides between
      several orders that satisfy (b): the payee's bankgiro or plusgiro digits in the text (Swedbank zero-pads the bankgiro; a
      hyphen inside the number is allowed), the payee IBAN as the counterparty IBAN, or the payee name's significant words in the
      description. Several candidates and no evidence: no match.

A debit that carries one of OUR end-to-end ids but names none of the open orders is another payment of ours: it never matches by
amount, the same rule the settlement trigger applies.

An order without a supplier invoice (skattekonto, salary) is never booked by its debit; the debit only links the order
(find_linkable_order_for_debit), and since that moves the order to executed, a final status, the rule is stricter: the order is
signed, the debit is from the order's own account, and besides amount and day it names the order.

An order and a debit are rows as dicts; a debit has {amount, currency, date, value_date?, cash_account_id, description, reference?,
counterparty_iban?, counterparty_account?, end_to_end_id?}.
"""

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from api.common.dates import add_days_iso
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import round_ore_double, to_double
from api.transactions.payments.order_status import PaymentOrderStatus

type OrderDebit = Mapping[str, Any]
type DebitMatchBasis = Literal["end_to_end_id", "amount_account_date", "payee"]
"""What decided the match, kept in the match log and the order's event."""
type DebitLinkBasis = Literal["end_to_end_id", "payee", "reference"]
"""What named the order in its debit besides amount, account and day, kept in the order's 'matched' event."""

DEBIT_WINDOW_DAYS_BEFORE = 1
DEBIT_WINDOW_DAYS_AFTER = 3

DEBIT_FEEDS = ("open_payments", "enable_banking")
"""The bank feeds whose debits may move a payment order without a person: rows the bank's own API delivered."""

DEBIT_SETTLEABLE_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = ("accepted", "awaiting_second_signer", "executed")
"""Orders whose own debit may settle them without a person: signed at the bank, not yet matched."""

DEBIT_LINKABLE_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = ("awaiting_signature", "awaiting_second_signer", "accepted", "executed")
"""Orders without a supplier invoice whose own debit may link them. awaiting_signature is here for a signing that finished while the
bank still answers RCVD: such an order counts only with signed_at, its own or its signing's (with_finished_signings)."""

# The end-to-end id shape Accounted gives its own payments.
_OWN_END_TO_END_ID = re.compile(r"ACC[0-9a-f]{32}", re.IGNORECASE | re.ASCII)
_NOT_DIGIT = re.compile(r"[^0-9]")
_SPACES = js_re(r"\s+")
# Legal forms and filler that every other name shares and so prove nothing.
_NAME_NOISE = frozenset(
  "ab hb kb ek for ekonomisk forening ltd limited inc llc gmbh oy oyj as asa aps bv sa plc co".split()
  + "the och and of in sweden sverige nordic group holding publ".split()
)
# A reference shorter than this ('Lön' alone, a short message) is in too many texts to count as evidence.
_MIN_REFERENCE_EVIDENCE = 6


def _digits(value: str | None) -> str:
  return _NOT_DIGIT.sub("", value or "")


def is_bank_feed_debit(debit: Mapping[str, Any]) -> bool:
  return (debit.get("import_source") or "") in DEBIT_FEEDS


def is_debit_settleable_order(order: Mapping[str, Any]) -> bool:
  """An order its own debit may settle: signed at the bank, with an invoice, not yet matched."""
  return (
    order["status"] in DEBIT_SETTLEABLE_ORDER_STATUSES
    and order.get("supplier_invoice_payment_id") is None
    and order.get("supplier_invoice_id") is not None
    and order.get("provider_payment_id") is not None
  )


def _currency(debit: OrderDebit) -> str:
  currency = debit.get("currency")
  return currency if currency is not None else "SEK"


def _same_amount(debit: OrderDebit, order: Mapping[str, Any]) -> bool:
  amount = to_double(debit["amount"])
  if not amount < 0 or _currency(debit) != order["currency"]:
    return False
  return round_ore_double(abs(amount)) == round_ore_double(to_double(order["amount"]))


def _own_account(debit: OrderDebit, order: Mapping[str, Any]) -> bool:
  return debit.get("cash_account_id") is not None and str(debit["cash_account_id"]) == str(order.get("cash_account_id"))


def _same_account(debit: OrderDebit, order: Mapping[str, Any]) -> bool:
  return debit.get("cash_account_id") is None or _own_account(debit, order)


def debit_in_execution_window(debit: OrderDebit, order: Mapping[str, Any]) -> bool:
  """Whether the debit's booking date or value date lies in the order's execution window."""
  requested = str(order["requested_execution_date"])
  from_, to = add_days_iso(requested, -DEBIT_WINDOW_DAYS_BEFORE), add_days_iso(requested, DEBIT_WINDOW_DAYS_AFTER)
  return any(bool(day) and from_ <= str(day) <= to for day in (debit.get("date"), debit.get("value_date")))


def _contains_giro_number(text: str | None, giro: str | None) -> bool:
  """Whether `text` carries the giro number: its digits in order, a hyphen allowed between any two, any number of leading zeros, and
  no other digit touching it. '0000055778815', '5577-8815' and '55778815' all carry 55778815; '155778815' does not."""
  if not text or not giro:
    return False
  digits = _digits(giro)
  # Short plusgiro numbers exist, but a run of four digits or fewer is in too many bank texts to count as evidence.
  if len(digits) < 5:
    return False
  return re.search(rf"(?:\A|[^0-9])0*{'-?'.join(digits)}(?:[^0-9]|\Z)", text) is not None


def _normalize_iban(iban: str | None) -> str | None:
  normalized = _SPACES.sub("", iban or "").upper()
  return normalized if len(normalized) >= 15 else None


def _fold_text(text: str) -> str:
  """Lower-cased with diacritics removed, so 'Åkeri' and 'AKERI' compare equal."""
  return re.sub("[\u0300-\u036f]", "", unicodedata.normalize("NFD", text)).lower()


def _significant_name_tokens(name: str | None) -> list[str]:
  return [t for t in re.split(r"[^a-z0-9]+", _fold_text(name or "")) if len(t) >= 3 and t not in _NAME_NOISE]


def _description_names_payee(description: str | None, payee_name: str | None) -> bool:
  """At least half of the name's significant words appear in the description (banks truncate names), one of them at least four
  characters long."""
  if not description:
    return False
  tokens = _significant_name_tokens(payee_name)
  if not tokens:
    return False
  text = _fold_text(description)
  found = [token for token in tokens if token in text]
  return len(found) >= math.ceil(len(tokens) / 2) and any(len(token) >= 4 for token in found)


def debit_names_payee(debit: OrderDebit, order: Mapping[str, Any]) -> bool:
  """Whether the debit's text or counterparty names the order's payee: the bankgiro or plusgiro digits, the payee IBAN as the
  counterparty IBAN, or the payee name in the description."""
  texts = (debit.get("description"), debit.get("reference"), debit.get("counterparty_account"))
  for giro in (order.get("payee_bankgiro"), order.get("payee_plusgiro")):
    if giro and any(_contains_giro_number(text, giro) for text in texts):
      return True
  payee_iban = _normalize_iban(order.get("payee_iban"))
  if payee_iban and payee_iban == _normalize_iban(debit.get("counterparty_iban")):
    return True
  return _description_names_payee(debit.get("description"), order.get("payee_name"))


def _end_to_end_id(debit: OrderDebit) -> str:
  return js_trim(debit.get("end_to_end_id") or "").lower()


def find_order_for_debit(debit: OrderDebit, candidates: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
  """findOrderForDebit: the open order this debit settles, as {order, confidence, basis}, or None. Anything not settleable among the
  candidates is ignored here too, so a stale list cannot book against a closed order."""
  open_ = [order for order in candidates if is_debit_settleable_order(order)]
  if not open_:
    return None

  end_to_end_id = _end_to_end_id(debit)
  if end_to_end_id:
    named = [order for order in open_ if order["end_to_end_id"].lower() == end_to_end_id]
    if len(named) == 1:
      return {"order": named[0], "confidence": 0.99, "basis": "end_to_end_id"}
    # One of ours naming none of the open orders is another payment, never settled here by its amount.
    if len(named) > 1 or _OWN_END_TO_END_ID.fullmatch(end_to_end_id):
      return None

  by_shape = [o for o in open_ if _same_amount(debit, o) and _same_account(debit, o) and debit_in_execution_window(debit, o)]
  with_payee = [order for order in by_shape if debit_names_payee(debit, order)]
  if len(with_payee) == 1:
    return {"order": with_payee[0], "confidence": 0.98, "basis": "payee"}
  if len(by_shape) == 1:
    return {"order": by_shape[0], "confidence": 0.95, "basis": "amount_account_date"}
  return None


def is_debit_linkable_order(order: Mapping[str, Any]) -> bool:
  """An order without an invoice its own debit may link: signed, at the bank, not yet linked."""
  return (
    order["purpose"] != "supplier_invoice"
    and order.get("supplier_invoice_id") is None
    and order["status"] in DEBIT_LINKABLE_ORDER_STATUSES
    and (order["status"] != "awaiting_signature" or order.get("signed_at") is not None)
    and order.get("matched_transaction_id") is None
    and order.get("supplier_invoice_payment_id") is None
    and order.get("provider_payment_id") is not None
  )


def _fold_spaces(text: str) -> str:
  return js_trim(_SPACES.sub(" ", _fold_text(text)))


def _debit_carries_reference(debit: OrderDebit, reference: str | None) -> bool:
  """Whether the debit's text carries the order's own reference: an OCR number as a run of its digits, a message compared folded."""
  wanted = _fold_spaces(reference or "")
  if len(wanted) < _MIN_REFERENCE_EVIDENCE:
    return False
  texts = (debit.get("description"), debit.get("reference"))
  if re.fullmatch(r"[0-9]+", wanted):
    return any(_contains_giro_number(text, wanted) for text in texts)
  return any(bool(text) and wanted in _fold_spaces(text) for text in texts if text)


def _debit_names_payee_account(debit: OrderDebit, order: Mapping[str, Any]) -> bool:
  """Whether the debit names the payee's bank account: its digits in the text, or the counterparty account ending in them (banks
  prefix the clearing number, some zero-padded). At least five digits."""
  account = _digits(order.get("payee_account"))
  if len(account) < 5:
    return False
  if _digits(debit.get("counterparty_account")).endswith(account):
    return True
  return any(_contains_giro_number(text, account) for text in (debit.get("description"), debit.get("reference")))


def debit_link_evidence(debit: OrderDebit, order: Mapping[str, Any]) -> DebitLinkBasis | None:
  """What in the debit names this order besides its amount, or None when nothing does."""
  end_to_end_id = _end_to_end_id(debit)
  if end_to_end_id and end_to_end_id == order["end_to_end_id"].lower():
    return "end_to_end_id"
  if debit_names_payee(debit, order) or _debit_names_payee_account(debit, order):
    return "payee"
  if _debit_carries_reference(debit, order.get("reference")):
    return "reference"
  return None


def find_linkable_order_for_debit(debit: OrderDebit, candidates: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
  """findLinkableOrderForDebit: the order without an invoice this debit is the payment of, as {order, basis}, or None. The debit
  moves exactly the order's amount from the order's own account on a day of its execution window, and names it. Two such orders are
  told apart only by the payee or the end-to-end id, never guessed: a salary run's message is the same on every payment."""
  open_ = [order for order in candidates if is_debit_linkable_order(order)]
  if not open_:
    return None

  def fits(order: Mapping[str, Any]) -> bool:
    return _same_amount(debit, order) and _own_account(debit, order) and debit_in_execution_window(debit, order)

  end_to_end_id = _end_to_end_id(debit)
  if end_to_end_id:
    named = [order for order in open_ if order["end_to_end_id"].lower() == end_to_end_id]
    if len(named) == 1:
      return {"order": named[0], "basis": "end_to_end_id"} if fits(named[0]) else None
    if len(named) > 1 or _OWN_END_TO_END_ID.fullmatch(end_to_end_id):
      return None

  by_shape = [order for order in open_ if fits(order)]
  if len(by_shape) == 1:
    basis = debit_link_evidence(debit, by_shape[0])
    return {"order": by_shape[0], "basis": basis} if basis else None
  by_payee = [order for order in by_shape if debit_link_evidence(debit, order) == "payee"]
  return {"order": by_payee[0], "basis": "payee"} if len(by_payee) == 1 else None


def debit_of_transaction(row: Mapping[str, Any]) -> dict[str, Any]:
  """A stored transactions row as the matchers read it."""
  original = row.get("original_description")
  return {
    "amount": row["amount"],
    "currency": row.get("currency"),
    "date": row["date"],
    "value_date": row.get("value_date"),
    "cash_account_id": row.get("cash_account_id"),
    "description": original if original is not None else row.get("description"),
    "reference": row.get("reference"),
    "counterparty_iban": row.get("counterparty_iban"),
    "counterparty_account": row.get("counterparty_account"),
    "end_to_end_id": row.get("end_to_end_id"),
  }
