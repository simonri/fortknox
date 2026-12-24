"""Whether a supplier invoice asks to be paid to an account the company does not have for that supplier (port of
src/lib/payments/payee-change.ts): the classic invoice fraud (a real-looking invoice, a new bankgiro), caught when the invoice
arrives instead of only in the pay dialog.

Pure. Accounts compare as keys in the database's own format (payment_order_payee_key: 'bankgiro:50501055',
'plusgiro:1234566', 'bank_account:8327:123456789', 'iban:SE45...'), so a key read here is the key create_payment_orders
derives and supplier_payee_confirmations stores.

  - same:                 the invoice states no account, or one the card already holds (any of its accounts), or only an IBAN
                          for a card that pays a domestic account;
  - new_supplier_account: the invoice states an account and the card has none;
  - changed:              the card has accounts and the invoice states another one;
  - first_payment:        the card holds it, but no payment a person approved has gone to it (only when the caller knows the
                          paid accounts).

Only changed, and new_supplier_account for a supplier the company has already paid, alert: a first invoice from a new supplier
has nothing to differ from, and the pay dialog already confirms a first payment.

What is compared is the account a payment would use, not every number the invoice prints. An IBAN decides a payment only when
the card has no domestic account (resolve_supplier_payee pays a bankgiro, then a plusgiro, then a bank account, never an IBAN
beside them), so an IBAN from an invoice's footer beside a card that pays a bankgiro changes nothing: the card may take it (the
backfill), and nothing waits for a person (crm#1220).

A stated payee source is a mapping with `payee_bankgiro`, `payee_plusgiro`, `payee_clearing`, `payee_account`, `payee_iban`; a
card one with `bankgiro`, `plusgiro`, `clearing_number`, `account_number`, `bank_account` (legacy free text, read only when it
carries a clearing/account separator, "8327-9 123456789"), `iban`. Every key is optional.
"""

from collections.abc import Collection, Mapping
from typing import Any, Literal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.payment_files.luhn import format_bankgiro_number, format_plusgiro_number

type PayeeChangeKind = Literal["same", "new_supplier_account", "changed", "first_payment"]
# What alerts: the invoice names an account the company has not confirmed for the supplier.
type PayeeAlert = Literal["changed", "new_supplier_account"]
type PayeeDecision = Literal["confirmed", "rejected"]
# Why a payment of the invoice is held back until a person acts.
type PayeeHold = Literal["payee_unconfirmed", "payee_rejected"]

_NON_DIGIT = js_re(r"\D")
_WS = js_re(r"\s")
# Same pattern as resolve_supplier_payee and payment_order_payee_check: an explicit separator, never a guessed split.
_FREE_TEXT_BANK_ACCOUNT = js_re(r"^(\d{4}|8\d{4})[-\s]+([\d\s-]{5,15})$")


def _digits(value: str | None) -> str:
  return _NON_DIGIT.sub("", value or "")


def _giro_key(type_: Literal["bankgiro", "plusgiro"], value: str | None) -> str | None:
  d = _digits(value)
  return f"{type_}:{d}" if d else None


def _bank_account_key(clearing: str | None, account: str | None) -> str | None:
  c, a = _digits(clearing), _digits(account)
  return f"bank_account:{c}:{a}" if c and a else None


def _iban_key(value: str | None) -> str | None:
  iban = _WS.sub("", value or "").upper()
  return f"iban:{iban}" if iban else None


def _is_iban_key(key: str) -> bool:
  return key.startswith("iban:")


def stated_payee_key(invoice: Mapping[str, Any]) -> str | None:
  """The account an invoice states, in the order payment_order_payee_check reads it (bankgiro, plusgiro, clearing and account,
  IBAN); None when the invoice states none."""
  return (
    _giro_key("bankgiro", invoice.get("payee_bankgiro"))
    or _giro_key("plusgiro", invoice.get("payee_plusgiro"))
    or _bank_account_key(invoice.get("payee_clearing"), invoice.get("payee_account"))
    or _iban_key(invoice.get("payee_iban"))
  )


def card_payee_keys(card: Mapping[str, Any]) -> list[str]:
  """Every account the supplier card holds, in payment priority (the first is the one a payment uses)."""
  free = _FREE_TEXT_BANK_ACCOUNT.search(js_trim(card.get("bank_account") or ""))
  keys = (
    _giro_key("bankgiro", card.get("bankgiro")),
    _giro_key("plusgiro", card.get("plusgiro")),
    _bank_account_key(card.get("clearing_number"), card.get("account_number")),
    _bank_account_key(free[1], free[2]) if free else None,
    _iban_key(card.get("iban")),
  )
  return list(dict.fromkeys(k for k in keys if k is not None))


def classify_payee_change(invoice: Mapping[str, Any], card: Mapping[str, Any], *, paid_payee_keys: Collection[str] | None = None) -> dict[str, Any]:
  """`{"kind", "stated_key", "card_key"}`: the account the invoice states, and the card's payment account (its first in the
  payment priority), as keys.

  `paid_payee_keys`: accounts a payment a person approved has gone to for this supplier. None when the caller did not read
  them: first_payment is then never answered, which changes no alert."""
  stated_key = stated_payee_key(invoice)
  card_keys = card_payee_keys(card)
  card_key = card_keys[0] if card_keys else None
  if stated_key is None:
    return {"kind": "same", "stated_key": None, "card_key": card_key}
  if card_key is None:
    return {"kind": "new_supplier_account", "stated_key": stated_key, "card_key": None}
  # The account a payment of the invoice would use: what the invoice states, unless that is only an IBAN and the card pays a
  # domestic account, which a payment then keeps using.
  paid_to = card_key if _is_iban_key(stated_key) and not _is_iban_key(card_key) else stated_key
  kind: PayeeChangeKind = "same"
  if paid_to not in card_keys:
    kind = "changed"
  elif paid_payee_keys is not None and paid_to not in paid_payee_keys:
    kind = "first_payment"
  return {"kind": kind, "stated_key": stated_key, "card_key": card_key}


def payee_alert_for(kind: PayeeChangeKind, has_paid_history: bool) -> PayeeAlert | None:
  """Whether the change alerts: a changed account always; a new account on an empty card only for a supplier the company has
  paid before (it was paid somewhere, and this is not it)."""
  if kind == "changed":
    return "changed"
  if kind == "new_supplier_account" and has_paid_history:
    return "new_supplier_account"
  return None


def payee_hold_for(alert: PayeeAlert | None, decision: PayeeDecision | None) -> PayeeHold | None:
  """What a payment of the invoice waits for: nothing once a person confirmed the account for the supplier, a person's
  confirmation while nobody decided, and a person's fix once someone rejected it."""
  if alert is None or decision == "confirmed":
    return None
  return "payee_rejected" if decision == "rejected" else "payee_unconfirmed"


def _parts(key: str) -> tuple[str, str, str]:
  """`const [type, a = '', b = ''] = key.split(':')`."""
  type_, a, b, *_ = [*key.split(":"), "", ""]
  return type_, a, b


def payee_key_label(key: str) -> str:
  """A key as people read it: "BG 5050-1055", "PG 123456-6", "8327 123456789", "IBAN SE45..."."""
  type_, a, b = _parts(key)
  match type_:
    case "bankgiro":
      return f"BG {a[: len(a) - 4]}-{a[-4:]}"
    case "plusgiro":
      return f"PG {a[: len(a) - 1]}-{a[-1:]}"
    case "bank_account":
      return f"{a} {b}"
    case "iban":
      return f"IBAN {' '.join(a[i : i + 4] for i in range(0, len(a), 4))}"
    case _:
      return key


def payee_key_giro(key: str) -> dict[str, str] | None:
  """The giro a key names (`{"giro", "type"}`), for a Bankgiro lookup of the registered name; None for an account or IBAN."""
  type_, value, _ = _parts(key)
  return {"giro": value, "type": type_} if type_ in ("bankgiro", "plusgiro") else None


def card_columns_for_key(key: str) -> dict[str, str | None] | None:
  """The supplier card columns that make the stated account the card's payment account: its own column(s) set, the columns a
  payment would read before it cleared (resolve_supplier_payee reads bankgiro, then plusgiro, then clearing and account, then
  the free text). The lower ones stay: they no longer decide anything. An IBAN is added beside the domestic accounts, which
  keep deciding a SEK payment. None for a key this cannot write."""
  type_, a, b = _parts(key)
  match type_:
    case "bankgiro":
      return {"bankgiro": format_bankgiro_number(a)} if a else None
    case "plusgiro":
      return {"bankgiro": None, "plusgiro": format_plusgiro_number(a)} if a else None
    case "bank_account":
      return {"bankgiro": None, "plusgiro": None, "clearing_number": a, "account_number": b} if a and b else None
    case "iban":
      return {"iban": a} if a else None
    case _:
      return None
