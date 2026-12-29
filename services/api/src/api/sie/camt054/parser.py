"""ISO 20022 camt.054 (BankToCustomerDebitCreditNotification): the bank's own notification of the payments credited to an
account, the file Swedish banks deliver in place of Bankgirot's BG Max (port of src/lib/import/camt054/parser.ts).

A bank feed shows a deposit as one row with no payer and no OCR. The notification lists the same booking as an entry (<Ntry>)
with one <TxDtls> per payment: who paid, with which OCR or invoice number, how much. This module reads that; like the BG Max
reader (api.sie.bgmax.parser) it never creates bank rows. api.sie.bgmax.attach attaches each entry's payments to the bank row
that is the entry.

Sources: the banks' own mappings from BG Max to camt.054:
  - Handelsbanken, "Conversion recommendations for the BgMax format" (March 2025);
  - Länsförsäkringar Bank, "Migration Guideline BGMAX for ISO 20022" (2022-12-20);
  - Nordea, "Changes to the CAMT.054C file structure" (2026-11-11).
They agree on the structure and differ in where a detail sits, so each detail is read from every place one of them puts it:
  - the receiving bankgiro: <CdtrAcct><Id><Othr> under the scheme BGNR on the payment, or the notification's own <Acct> typed
    BGNR; a bank may leave it out altogether;
  - the payment's amount: <AmtDtls><TxAmt><Amt>, or <Amt> directly under <TxDtls> (camt.054.001.08);
  - the payer: <Dbtr><Nm> or <Dbtr><Pty><Nm>, the organisation number in <OrgId>, the payer's bankgiro in <DbtrAcct>;
  - references: an OCR in <CdtrRefInf><Ref>, invoice and credit note numbers in <RfrdDocInf><Nb> (CINV, CREN), free text in
    <Ustrd> and <AddtlRmtInf>;
  - the bank's id for the payment: <ClrSysRef>, <AcctSvcrRef> or <PmtInfId>.

Only booked credit entries are read. An entry whose payments do not add up to the entry is left out (counted in
rejected_deposits), because its split would not explain the bank row. Amounts are whole öre until the very end.

A parse result, under its TS keys: {deposits, rejected_deposits (left out: the payments do not add up, or the entry cannot be
read), skipped_entries (no deposit to attach: debits, pending or reversed entries, entries without payment details), date_from,
date_to, issues: [{entry (1-based; 0: the whole file), severity, message}]}. A deposit is the BG Max parser's shape with
`bankgiro` None when the notification names none or several for the entry, and `value_date`, `booked` (always True: `date` is
the day the bank booked the entry) and `account` (the account the notification is for). Of a payment, `payer_bankgiro` is the
payer's account as the bank gives it (a bankgiro formatted, else the IBAN or number), `bgc_serial` the bank's id for the
payment, and `reference_code` follows BG Max's Tabell 5: '2' an OCR, '3' another reference, '0' none."""

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.common.js_json import js_to_number
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.money import round_ore
from api.sie.bank_file.account_identity import account_identity
from api.sie.bank_file.types import BankFileAccountIdentity
from api.sie.bgmax.parser import bankgiro, org_number
from api.sie.shared.encoding import prepare_content
from api.sie.shared.iso20022_xml import (
  extract_all_text,
  extract_amount,
  extract_elements,
  extract_entry_date,
  extract_nested_text,
  extract_text_content,
  plain_xml,
  strip_namespace_prefixes,
)

_CAMT054_ELEMENT = js_re(r"<(?:[A-Za-z_][\w.-]*:)?BkToCstmrDbtCdtNtfctn(?=[\s>/])", "i")
"""The message's own element, prefixed or not. A statement that only mentions camt.054 in a text has none."""


def detect_camt054(content: str) -> bool:
  """detectCamt054: whether the content is a camt.054 notification: XML that carries the message's element, whatever the file
  is called."""
  prepared = js_trim(prepare_content(content))
  return prepared.startswith("<") and _CAMT054_ELEMENT.search(prepared) is not None


_XS_DECIMAL = re.compile(r"\+?([0-9]*)(?:\.([0-9]*))?")


def _decimal_to_ore(value: str) -> int | None:
  """An xs:decimal amount as whole öre ("100", "100.5", "+100.00", ".50"); None when it is not one, is negative, or has more
  than two decimals that matter."""
  match = _XS_DECIMAL.fullmatch(js_trim(value))
  if not match:
    return None
  whole, fraction = match[1], match[2] or ""
  if not whole + fraction or fraction[2:].strip("0"):
    return None
  return int(whole or "0") * 100 + int(fraction[:2].ljust(2, "0"))


def _is_true(value: str | None) -> bool:
  """xs:boolean: "true" or "1"."""
  return value is not None and js_trim(value).lower() in ("true", "1")


_CREDIT_DOCUMENTS = frozenset({"CREN", "CNFA"})
"""The <RfrdDocInf> type codes that name a credit note the payment deducts."""
_READ_DOCUMENTS = _CREDIT_DOCUMENTS | {None, "CINV", "MSIN", "HIRI", "SBIN", "DEBN", "DNFA"}
"""Those, and the ones that name an invoice the payment settles; with no code at all the number is read as one too."""

_SPACES = js_re(r"\s+")


def _text(value: str | None) -> str | None:
  return js_trim(_SPACES.sub(" ", value or "")) or None


def _upper(value: str | None) -> str | None:
  return value.upper() if value is not None else None


def _account_bankgiro(account: str) -> str | None:
  """The bankgiro an account element names under the scheme BGNR (<SchmeNm><Prtry> or <SchmeNm><Cd>), formatted."""
  for other in extract_elements(account, "Othr"):
    if _upper(extract_nested_text(other, "SchmeNm", "Prtry") or extract_nested_text(other, "SchmeNm", "Cd")) == "BGNR":
      return bankgiro(extract_text_content(other, "Id") or "")
  return None


def _account_as_given(account: str) -> str | None:
  """A counterparty account as the bank gives it: a bankgiro formatted, else the IBAN, else the number."""
  return _account_bankgiro(account) or _text(extract_text_content(account, "IBAN")) or _text(extract_nested_text(account, "Othr", "Id"))


_AFTER_ACCOUNT_ID = js_re(r"<(?:Tp|Ccy|Nm|Ownr|Svcr)(?=[\s>/])", "i")
"""What follows the account's own <Id>: its type, currency and name, then its owner and servicer, who carry ids of their own."""
_GIRO_SHAPED = re.compile(r"[0-9]{3,4}-?[0-9]{4}")
"""A bankgiro is 7 or 8 digits: a name that is anything else is a name."""


def _before(xml: str, pattern: re.Pattern[str]) -> str:
  """The part of the element before the first match; all of it when there is none."""
  match = pattern.search(xml)
  return xml[: match.start()] if match else xml


def _notification_account(account: str | None) -> tuple[BankFileAccountIdentity | None, str | None]:
  """The account a notification is for and the bankgiro it names, read from the account's own <Id> (the owner's organisation
  number is an <Othr> id too, and is not the account). Länsförsäkringar types the account BGNR and prints the bankgiro as its
  name; a notification may also identify the account by the bankgiro itself. Neither is a bank account number."""
  if not account:
    return None, None
  own_id = _before(account, _AFTER_ACCOUNT_ID)
  own_giro = _account_bankgiro(own_id)
  if own_giro:
    return None, own_giro
  typed = _upper(extract_nested_text(account, "Tp", "Prtry")) == "BGNR"
  name = js_trim(extract_text_content(account, "Nm") or "") if typed else ""
  identity = account_identity(iban=extract_text_content(own_id, "IBAN"), account_number=extract_nested_text(own_id, "Othr", "Id"))
  return identity, bankgiro(name) if _GIRO_SHAPED.fullmatch(name) else None


@dataclass(slots=True)
class _Payment:
  ore: int | None
  """Unsigned; None when the payment states no amount of its own."""
  currency: str | None
  debit: bool
  """The payment is itself a debit inside the entry (<CdtDbtInd>DBIT)."""
  credit_note_only: bool
  """Every structured remittance of the payment is a credit note: a deduction the bank reports on its own."""
  receiver_bankgiro: str | None
  read: dict[str, Any]


_AFTER_OWN_AMOUNT = js_re(r"<(?:AmtDtls|Avlbty|BkTxCd|Chrgs|Intrst|RltdPties|RltdAgts|RmtInf)(?=[\s>/])", "i")
"""The elements of <TxDtls> that follow its own <Amt> and <CdtDbtInd> and may hold amounts of their own."""


def _first(xml: str, tag: str) -> str:
  elements = extract_elements(xml, tag)
  return elements[0] if elements else ""


def _is_credit_note(part: str, codes: Sequence[str | None]) -> bool:
  if any(code in _CREDIT_DOCUMENTS for code in codes):
    return True
  return extract_amount(part, "CdtNoteAmt") is not None and extract_amount(part, "RmtdAmt") is None


def _references(structured: Sequence[str]) -> tuple[list[str], list[str], int]:
  """What the structured remittances name: the OCRs, every reference (the OCRs first, then the invoice numbers, then what a
  credit note names), and how many of them are credit notes."""
  ocr: list[str] = []
  invoice_numbers: list[str] = []
  credit_references: list[str] = []
  credits_ = 0
  for part in structured:
    documents = [
      (_upper(extract_nested_text(doc, "CdOrPrtry", "Cd") or extract_nested_text(doc, "CdOrPrtry", "Prtry")), _text(extract_text_content(doc, "Nb")))
      for doc in extract_elements(part, "RfrdDocInf")
    ]
    # A document of another kind (a purchase order, a contract, a statement of account) is not an invoice: its number is left
    # out, so it never suggests the invoice that happens to share it.
    numbers = [number for code, number in documents if number and code in _READ_DOCUMENTS]
    creditor_references = [ref for element in extract_elements(part, "CdtrRefInf") if (ref := _text(extract_text_content(element, "Ref")))]
    if _is_credit_note(part, [code for code, _ in documents]):
      credits_ += 1
      credit_references += [*creditor_references, *numbers]
    else:
      ocr += creditor_references
      invoice_numbers += numbers
  return ocr, list(dict.fromkeys([*ocr, *invoice_numbers, *credit_references])), credits_


def _parse_payment(tx: str) -> _Payment:
  refs = _first(tx, "Refs")
  # <TxDtls>'s own <Amt> (camt.054.001.08) sits between <Refs> and the rest.
  own = _before(tx.replace(refs, "", 1), _AFTER_OWN_AMOUNT)
  stated = extract_amount(_first(tx, "TxAmt")) or extract_amount(own) or extract_amount(_first(tx, "InstdAmt"))

  parties = _first(tx, "RltdPties")
  debtor = _first(parties, "Dbtr")
  organisation = _first(debtor, "OrgId")
  payer_org = org_number(extract_nested_text(organisation, "Othr", "Id") or extract_nested_text(organisation, "Other", "Id") or "")

  remittance = "".join(extract_elements(tx, "RmtInf"))
  structured = extract_elements(remittance, "Strd")
  ocr, references, credit_notes = _references(structured)
  reference = references[0] if references else None
  messages = [*extract_all_text(remittance, "Ustrd"), *extract_all_text(remittance, "AddtlRmtInf")]
  ids = (_text(extract_text_content(refs, tag)) for tag in ("ClrSysRef", "AcctSvcrRef", "PmtInfId", "TxId"))

  return _Payment(
    ore=_decimal_to_ore(stated["value"]) if stated else None,
    currency=stated["currency"] if stated else None,
    debit=_upper(extract_text_content(own, "CdtDbtInd")) == "DBIT",
    credit_note_only=bool(structured) and credit_notes == len(structured),
    receiver_bankgiro=_account_bankgiro(_first(parties, "CdtrAcct")),
    read={
      "payer_bankgiro": _account_as_given(_first(parties, "DbtrAcct")),
      "reference": reference,
      "reference_code": "0" if reference is None else "2" if reference in ocr else "3",
      "extra_references": references[1:],
      "message": _text(" ".join(messages)),
      "payer_name": _text(extract_text_content(debtor, "Nm")),
      "payer_org_number": payer_org if payer_org and len(payer_org) == 10 else None,
      "bgc_serial": next((id_ for id_ in ids if id_), None),
    },
  )


def _signed_ore(payments: Sequence[_Payment], entry_ore: int) -> list[int] | None:
  """The signed öre of each payment, when they add up to the entry: as stated (a payment marked DBIT subtracts), or, when that
  does not add up, with each payment that is only a credit note subtracted (Länsförsäkringar reports a BG Max deduction as a
  payment of its own). None when neither reading explains the entry."""
  amounts = [payment.ore for payment in payments if payment.ore is not None]
  if len(amounts) < len(payments):
    return None
  stated = [-ore if payment.debit else ore for ore, payment in zip(amounts, payments, strict=True)]
  if sum(stated) == entry_ore:
    return stated
  deducted = [-ore if payment.debit or payment.credit_note_only else ore for ore, payment in zip(amounts, payments, strict=True)]
  return deducted if sum(deducted) == entry_ore else None


_ENTRY = js_re(r"<Ntry(?=[\s>/])", "i")
_ENTRY_DETAILS = js_re(r"<NtryDtls(?=[\s>/])", "i")
_MESSAGE_END = js_re(r"<\/BkToCstmrDbtCdtNtfctn\s*>", "i")
_SERIAL = re.compile(r"[0-9]{1,5}")


class _Reader:
  def __init__(self) -> None:
    self.deposits: list[dict[str, Any]] = []
    self.issues: list[dict[str, Any]] = []
    self.rejected = self.skipped = self.entry_no = 0

  def issue(self, severity: str, message: str, entry: int | None = None) -> None:
    self.issues.append({"entry": self.entry_no if entry is None else entry, "severity": severity, "message": message})

  def notification(self, notification: str) -> None:
    account_element = _first(_before(notification, _ENTRY), "Acct")
    account, giro = _notification_account(account_element)
    account_currency = extract_text_content(account_element, "Ccy")
    for entry in extract_elements(notification, "Ntry"):
      self.entry_no += 1
      self._entry(entry, account, giro, account_currency)

  def _entry(self, entry: str, account: BankFileAccountIdentity | None, account_giro: str | None, account_currency: str | None) -> None:
    number = self.entry_no
    # The entry's own fields come before its details; read them there so a payment's amount, date or indicator is never taken
    # for the entry's.
    head = _before(entry, _ENTRY_DETAILS)

    # A pending or informational entry is not a booking yet, and a reversal or a debit is no deposit.
    status = _upper(extract_nested_text(head, "Sts", "Cd") or extract_text_content(head, "Sts"))
    if status in ("PDNG", "INFO"):
      self.skipped += 1
      self.issue("info", f"Post {number} är inte bokförd ({status}) och hoppas över.")
      return
    if _is_true(extract_text_content(head, "RvslInd")) or _upper(extract_text_content(head, "CdtDbtInd")) != "CRDT":
      self.skipped += 1
      return
    details = extract_elements(entry, "TxDtls")
    if not details:
      self.skipped += 1
      self.issue("info", f"Post {number} saknar betalningsuppgifter och hoppas över.")
      return

    value_date = extract_entry_date(head, "ValDt")
    day = extract_entry_date(head, "BookgDt") or value_date
    stated = extract_amount(head)
    entry_ore = _decimal_to_ore(stated["value"]) if stated else None
    if not day or stated is None or entry_ore is None:
      self.rejected += 1
      self.issue("error", f"Post {number} har inget giltigt datum eller belopp; den kopplas inte.")
      return
    currency = (stated["currency"] or account_currency or "SEK").upper()

    payments = [_parse_payment(tx) for tx in details]
    # A single payment that states no amount of its own is the whole entry.
    if len(payments) == 1 and payments[0].ore is None:
      payments[0].ore = entry_ore
    foreign = any(payment.currency not in (None, currency) for payment in payments)
    signed = None if foreign else _signed_ore(payments, entry_ore)
    if signed is None:
      self.rejected += 1
      self.issue("error", f"Postens belopp stämmer inte med summan av dess betalningar (post {number}); posten kopplas inte.")
      return

    # <Btch> states the batch the bank booked as this entry: its payment count and, at some banks, the deposit serial number as
    # its id.
    batches = extract_elements(entry, "Btch")
    declared = [js_to_number(count) if (count := extract_text_content(batch, "NbOfTxs")) else math.nan for batch in batches]
    if declared and all(math.isfinite(count) for count in declared) and sum(declared) != len(payments):
      self.issue("warning", f"Antalet betalningar i post {number} stämmer inte med postens uppgift.")
    batch_id = (extract_text_content(batches[0], "MsgId") or "") if len(batches) == 1 else ""

    receivers = {payment.receiver_bankgiro for payment in payments if payment.receiver_bankgiro}
    self.deposits.append(
      {
        "bankgiro": next(iter(receivers)) if len(receivers) == 1 else None if receivers else account_giro,
        "bank_account": (account["iban"] or account["account_number"]) if account else None,
        "account": account,
        "date": day,
        "value_date": value_date,
        "booked": True,
        "serial": batch_id if _SERIAL.fullmatch(batch_id) else None,
        "amount": round_ore(Decimal(entry_ore) / 100),
        "currency": currency,
        "payments": [
          {"kind": "deduction" if ore < 0 else "payment", "amount": round_ore(Decimal(ore) / 100), **payment.read}
          for ore, payment in zip(signed, payments, strict=True)
        ],
      }
    )


def parse_camt054(content: str) -> dict[str, Any]:
  """parseCamt054: the notification read. Never raises on content: every problem becomes an issue, and an entry whose payments
  do not add up to it is left out, because its split would not explain the bank row."""
  xml = strip_namespace_prefixes(plain_xml(prepare_content(content)))
  reader = _Reader()
  for notification in extract_elements(xml, "Ntfctn"):
    reader.notification(notification)

  # A file cut short loses what was not yet closed: say so, as the BG Max reader does for a missing end record.
  if not _MESSAGE_END.search(xml):
    cut = {"entry": 0, "severity": "warning", "message": "Filen saknar sitt slut (</BkToCstmrDbtCdtNtfctn>); den kan vara avkortad."}
    reader.issues.insert(0, cut)
  if reader.entry_no == 0:
    reader.issue("error", "Inga poster (<Ntry>) hittades i camt.054-filen.", entry=0)

  dates = [deposit["date"] for deposit in reader.deposits]
  return {
    "deposits": reader.deposits,
    "rejected_deposits": reader.rejected,
    "skipped_entries": reader.skipped,
    "date_from": min(dates, default=None),
    "date_to": max(dates, default=None),
    "issues": reader.issues,
  }
