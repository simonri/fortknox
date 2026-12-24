"""Whose giro number a bank row shows (port of src/lib/transactions/giro-counterparty.ts, banking.api.18; crm#1204): read
from the bank's own text and the company's own records, never guessed.

A bank row that names nobody but a bankgiro number is, in most cases, not a payment from or to that number's holder. It is
Bankgirot settling through the company's OWN bankgiro: a deposit ("BG 123-4567 00012", "1234566: Bankgiro inbetalning")
credits the day's incoming payments as one row, and a leverantörsbetalning ("LBE 123-4567") debits the day's supplier
payments as one row. The bank prints the company's own number; the payers and payees are listed only in Bankgirot's
specification.

The reading, in order:
  1. the bank gave a name (a merchant name, or words in its text): nothing to add;
  2. Bankgirot's deposit or leverantörsbetalning phrasing: the company's own bankgiro, `on_file` when it is the giro in its
     settings or on a cash account;
  3. a giro number in the row equal to one the company has on file: own;
  4. an outgoing row whose counterparty giro (the bank's counterparty account, or a BG/PG number in the text) is on exactly
     one supplier card: that supplier's name;
  5. otherwise nothing: a guess is worse than the number.

Derived, never stored. The MCP transaction list, the BgMax attach and the supplier-invoice matcher
(counterparty_giro_digits) read rows here. The web page reads them in the browser with its own copy
(apps/web/src/lib/transactions/giro-counterparty.ts), which also holds the page's words (giroSentence, giroShortLabel).

A row is a mapping of the bank-row fields the reading looks at: amount, description, original_description, merchant_name,
counterparty_account, reference.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import to_double
from api.payment_files.luhn import format_bankgiro_number, format_plusgiro_number, validate_bankgiro_number, validate_plusgiro_number

type GiroScheme = Literal["bankgiro", "plusgiro"]
type OwnGiroKind = Literal["own_deposit", "own_payout"]


@dataclass(frozen=True)
class SupplierGiro:
  scheme: GiroScheme
  names: tuple[str, ...]


@dataclass(frozen=True)
class GiroRegister:
  """Giro numbers as giro_key writes them (digits, no leading zeros)."""

  own: Mapping[str, GiroScheme]
  suppliers: Mapping[str, SupplierGiro]
  """Every distinct supplier name that carries the number."""


@dataclass(frozen=True)
class OwnGiro:
  """Bankgirot through the company's own giro: incoming payments (deposit) or supplier payments (payout), one row for
  many."""

  kind: OwnGiroKind
  scheme: GiroScheme
  giro: str
  """Formatted, e.g. "123-4566"."""
  on_file: bool
  """True when the number is the company's own on file; False when only Bankgirot's phrasing says so."""


@dataclass(frozen=True)
class SupplierCounterparty:
  scheme: GiroScheme
  giro: str
  name: str
  """The one supplier card that carries the number."""
  kind: Literal["supplier"] = "supplier"


type GiroCounterparty = OwnGiro | SupplierCounterparty


class GiroRegisterSource(TypedDict):
  own: Iterable[Mapping[str, Any]]
  """{bankgiro, plusgiro} of the company's settings and cash accounts."""
  suppliers: Iterable[Mapping[str, Any]]
  """{name, bankgiro, plusgiro} of the supplier cards."""


_NON_DIGITS = js_re(r"\D", "g")
_LEADING_ZEROS = js_re(r"^0+")


def giro_key(value: str | None) -> str:
  """Digits without leading zeros: banks pad giro numbers to 10 or 13 digits ("BG 0000005786439")."""
  return _LEADING_ZEROS.sub("", _NON_DIGITS.sub("", value or ""), count=1)


def format_giro(digits: str, scheme: GiroScheme) -> str:
  return format_plusgiro_number(digits) if scheme == "plusgiro" else format_bankgiro_number(digits)


def _is_valid(digits: str, scheme: GiroScheme) -> bool:
  return validate_plusgiro_number(digits) if scheme == "plusgiro" else validate_bankgiro_number(digits)


def build_giro_register(source: GiroRegisterSource) -> GiroRegister:
  own: dict[str, GiroScheme] = {}
  for row in source["own"]:
    if bg := giro_key(row.get("bankgiro")):
      own[bg] = "bankgiro"
    if pg := giro_key(row.get("plusgiro")):
      own.setdefault(pg, "plusgiro")
  suppliers: dict[str, SupplierGiro] = {}

  def add(digits: str, scheme: GiroScheme, name: str) -> None:
    if not digits or not name or digits in own:
      return
    entry = suppliers.get(digits) or SupplierGiro(scheme, ())
    if all(n.lower() != name.lower() for n in entry.names):
      entry = SupplierGiro(entry.scheme, (*entry.names, name))
    suppliers[digits] = entry

  for row in source["suppliers"]:
    name = js_trim(row.get("name") or "")
    add(giro_key(row.get("bankgiro")), "bankgiro", name)
    add(giro_key(row.get("plusgiro")), "plusgiro", name)
  return GiroRegister(own, suppliers)


def _bank_text(row: Mapping[str, Any]) -> str:
  """What the bank wrote: the ingest-time text, not a title the person edited."""
  return js_trim(row.get("original_description") or row.get("description") or "")


# Bankgirot's phrasing for a settlement through the company's own giro, as the Swedish banks print it (observed on
# production rows). Each captures the giro number.
_OWN_DEPOSIT_PHRASES = (
  js_re(r"^BG\s*0*(\d{3,4}-?\d{4})(?:\s+\d+)?$", "i"),  # SEB, Open Payments: "BG 123-4567  00012"
  js_re(r"^BGGIRERING\s*0*(\d{7,8})(?:\s+\d+)?$", "i"),  # Danske Bank
  js_re(r"^BI\s+0*(\d{7,8})(?:\s+\d+)?$", "i"),  # Danske Bank
  js_re(r"^0*(\d{7,8}):?\s*Bankgiro\s*inbetalning$", "i"),  # Swedbank statement file
  js_re(r"^0*(\d{7,8})\s+BG-IN[SB]\S*$", "i"),  # Länsförsäkringar: "1234567 BG-INSÄTTNING"
)
_OWN_PAYOUT_PHRASES = (
  js_re(r"^LB[A-Z]?\s*0*(\d{3,4}-?\d{4})$", "i"),  # SEB leverantörsbetalningar: "LBE 123-4567", "LBS1234-5678"
)
# Swedbank's feed says only "Bankgiro inbetalning" and sends the number as the reference.
_BARE_DEPOSIT_PHRASE = js_re(r"^Bankgiro\s*inbetalning$", "i")
_BARE_REFERENCE = js_re(r"^\s*0*\d{7,8}\s*$")


def _amount(row: Mapping[str, Any]) -> float:
  return to_double(row.get("amount") or 0)


def _own_phrase(row: Mapping[str, Any]) -> tuple[OwnGiroKind, str] | None:
  """The kind and the giro digits of Bankgirot's settlement phrasing, or None."""
  text = _bank_text(row)
  if not text:
    return None
  amount = _amount(row)
  phrases = _OWN_DEPOSIT_PHRASES if amount > 0 else _OWN_PAYOUT_PHRASES if amount < 0 else ()
  for pattern in phrases:
    m = pattern.search(text)
    if m:
      digits = giro_key(m.group(1))
      return ("own_deposit" if amount > 0 else "own_payout", digits) if validate_bankgiro_number(digits) else None
  if amount > 0 and _BARE_DEPOSIT_PHRASE.search(text) and _BARE_REFERENCE.search(row.get("reference") or ""):
    digits = giro_key(row.get("reference"))
    if validate_bankgiro_number(digits):
      return "own_deposit", digits
  return None


# Words a bank prints around a giro number that name nobody.
# fmt: off
_GENERIC_WORDS = frozenset({
  "bg", "pg", "bi", "lb", "lbe", "lbs", "lbp", "bankgiro", "bankgirot", "plusgiro", "giro", "bggirering",
  "girering", "inbetalning", "inbetalningar", "insättning", "insattning", "ins", "inb", "kontoins", "betalning", "bet", "via", "internet",
  "ocr", "bm", "ref", "referens", "nr", "autogiro",
})
# fmt: on
_WORD_BREAK = js_re(r"[^a-zåäöéü]+")


def _names_nobody(row: Mapping[str, Any]) -> bool:
  """True when neither the merchant name nor the bank's text carries a word beyond giro numbers and payment words."""
  words = _WORD_BREAK.split(f"{_bank_text(row)} {row.get('merchant_name') or ''}".lower())
  return not any(len(w) >= 2 and w not in _GENERIC_WORDS for w in words)


class _Candidate(TypedDict):
  digits: str
  # None when the number alone does not say which giro it is.
  scheme: GiroScheme | None
  # A bare 7-8 digit number: only trusted when it equals the company's own giro.
  bare: bool


_PREFIXED_GIRO = js_re(r"\b(BG|PG)\s*0*(\d{3,4}-\d{4}|\d{1,7}-\d|\d{2,8})(?![\d-])", "gi")
_HYPHENATED_BG = js_re(r"(?<![\d-])(\d{3,4}-\d{4})(?![\d-])", "g")
_BARE_NUMBER = js_re(r"(?<![\d-])0*(\d{7,8})(?![\d-])", "g")
_ACCOUNT_BG = js_re(r"^0*\d{3,4}-\d{4}$")
_ACCOUNT_PG = js_re(r"^0*\d{1,7}-\d$")
_ACCOUNT_BARE = js_re(r"^0*\d{5,8}$")


def _candidates(row: Mapping[str, Any]) -> list[_Candidate]:
  out: list[_Candidate] = []

  def push(c: _Candidate) -> None:
    if len(c["digits"]) < 2:
      return
    scheme = c["scheme"]
    valid = _is_valid(c["digits"], scheme) if scheme else validate_bankgiro_number(c["digits"]) or validate_plusgiro_number(c["digits"])
    if valid and not any(o["digits"] == c["digits"] and o["bare"] == c["bare"] for o in out):
      out.append(c)

  account = js_trim(row.get("counterparty_account") or "")
  if _ACCOUNT_BG.search(account):
    push({"digits": giro_key(account), "scheme": "bankgiro", "bare": False})
  elif _ACCOUNT_PG.search(account):
    push({"digits": giro_key(account), "scheme": "plusgiro", "bare": False})
  elif _ACCOUNT_BARE.search(account):
    push({"digits": giro_key(account), "scheme": None, "bare": False})

  text = f"{_bank_text(row)} {row.get('merchant_name') or ''}"
  for m in _PREFIXED_GIRO.finditer(text):
    push({"digits": giro_key(m.group(2)), "scheme": "plusgiro" if m.group(1).upper() == "PG" else "bankgiro", "bare": False})
  for m in _HYPHENATED_BG.finditer(text):
    push({"digits": giro_key(m.group(1)), "scheme": "bankgiro", "bare": False})
  for m in _BARE_NUMBER.finditer(text):
    push({"digits": giro_key(m.group(1)), "scheme": None, "bare": True})
  return out


def counterparty_giro_digits(row: Mapping[str, Any]) -> list[str]:
  """The giro numbers that identify the row's counterparty, for matching it to a supplier invoice: the bank's
  counterparty account and BG/PG numbers in its text. Empty for Bankgirot's settlement through the company's own giro,
  whose printed number is never the payee's."""
  if _own_phrase(row) is not None:
    return []
  return list(dict.fromkeys(c["digits"] for c in _candidates(row) if not c["bare"]))


def may_read_giro(row: Mapping[str, Any]) -> bool:
  """Whether the row can carry a giro reading at all: lets a caller skip loading the register."""
  return _own_phrase(row) is not None or (_names_nobody(row) and len(_candidates(row)) > 0)


def giro_counterparty_for_wire(reading: GiroCounterparty) -> dict[str, Any]:
  """The reading as API and MCP rows carry it. `on_file: false` means only Bankgirot's phrasing says the giro is the
  company's own."""
  wire: dict[str, Any] = {"kind": reading.kind, "scheme": reading.scheme, "giro": reading.giro}
  return wire | ({"name": reading.name} if isinstance(reading, SupplierCounterparty) else {"on_file": reading.on_file})


def read_giro_counterparty(row: Mapping[str, Any], register: GiroRegister | None) -> GiroCounterparty | None:
  if not _names_nobody(row):
    return None
  own: Mapping[str, GiroScheme] = register.own if register else {}

  phrase = _own_phrase(row)
  if phrase:
    kind, digits = phrase
    return OwnGiro(kind, "bankgiro", format_giro(digits, "bankgiro"), on_file=digits in own)
  amount = _amount(row)
  if amount == 0:
    return None

  found = _candidates(row)
  own_hit = next((c["digits"] for c in found if c["digits"] in own), None)
  if own_hit is not None:
    scheme = own[own_hit]
    return OwnGiro("own_deposit" if amount > 0 else "own_payout", scheme, format_giro(own_hit, scheme), on_file=True)

  # A deposit's giro is the receiving one: only an outgoing payment names its payee by giro.
  if amount > 0 or register is None:
    return None
  hits = [(c, register.suppliers[c["digits"]]) for c in found if not c["bare"] and c["digits"] in register.suppliers]
  if len({name.lower() for _, entry in hits for name in entry.names}) != 1:
    return None
  candidate, entry = hits[0]
  scheme = candidate["scheme"] or entry.scheme
  return SupplierCounterparty(scheme, format_giro(candidate["digits"], scheme), entry.names[0])
