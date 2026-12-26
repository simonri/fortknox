"""src/lib/invoices/autogiro/reports.ts: reports from Bankgirot for Autogiro, in the new file layout.

Source: Bankgirot, "Bg Autogiro Teknisk manual" (november 2021), chapter 8: Betalningsspecifikation (8.2: deposits TK15 with
their debits TK82, payout batches TK16 with TK32, refunds TK17 with TK77, end record TK09), Medgivandeavisering (8.3: TK73),
Avvisade betalningar (8.4: TK82 and TK32 with a comment code), Medgivanden via Internetbanken (8.6: TK51-TK56 and TK59, the
same in both layouts) and Utdrag ur Medgivanderegistret (8.8: register records without opening or end record). Every report
but the last two opens each section with a TK01 that names its content in positions 45-64.

The old layout carries less on file (3.3), and Bankgirot recommends the new one, so an old-layout report is recognised and
refused rather than misread. A file Bankgirot sealed keeps its TK00 and TK99 records; they are skipped here and checked with
verify_autogiro_seal.

Parsers never raise on content: every problem becomes an issue with its line number. Amounts are summed in whole öre and
returned in kronor.
"""

import dataclasses
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, TypedDict

from api.common.zod import js_trim
from api.invoices.autogiro_codes import MANDATE_COMMENT_CODES, MANDATE_INFORMATION_CODES, REJECTION_COMMENT_CODES
from api.invoices.autogiro_records import (
  AutogiroBankAccount,
  NumberedRecord,
  field,
  read_amount,
  read_bank_account,
  read_bankgiro,
  read_date,
  read_identity_number,
  read_number,
  read_ore,
  read_text,
  split_records,
)


class AutogiroIssue(TypedDict):
  line: int
  """1-based line number in the file; 0 for the file as a whole."""
  severity: Literal["warning", "error"]
  message: str


type AutogiroReportKind = Literal["payment_specification", "mandate_notice", "rejected_payments", "internet_bank_mandates", "mandate_register"]


@dataclass(frozen=True, slots=True)
class AutogiroReportDetection:
  """`unsupported` is an Autogiro report this module does not read: the old layout, or a report v1 has no use for (its TK01
  content is given)."""

  kind: AutogiroReportKind | Literal["unsupported"]
  reason: Literal["old_layout", "other_report"] | None = None
  content: str | None = None


@dataclass(slots=True)
class AutogiroSectionHeader:
  line: int
  """1-based line of the section's opening record."""
  customer_number: str | None
  """The payee's Kundnummer at Bankgirot, without zero padding."""
  bankgiro: str | None
  """The payee's bankgiro, formatted ("123-4567")."""
  written_on: str | None
  """The day Bankgirot wrote the file, YYYY-MM-DD."""


_NEW_SECTION = "Ett nytt avsnitt börjar innan det förra avslutades med en slutpost."
_OUTSIDE_SECTION = "Posten ligger utanför ett avsnitt."
_NO_END_RECORD = "Filen slutar utan slutpost (TK09)."


def _error(line: int, message: str) -> AutogiroIssue:
  return {"line": line, "severity": "error", "message": message}


def _warning(line: int, message: str) -> AutogiroIssue:
  return {"line": line, "severity": "warning", "message": message}


def _unsealed(content: str) -> tuple[list[NumberedRecord], bool]:
  """The records without the seal's TK00 and TK99, and whether the file had one."""
  records = split_records(content)
  first = records[0].text if records else ""
  sealed = first.startswith("00") and field(first, 9, 12) == "HMAC" and len(records) > 1 and records[-1].text.startswith("99")
  return (records[1:-1] if sealed else records), sealed


def _is_new_layout_opening(line: str) -> bool:
  """Positions 3-22 of a new-layout TK01 hold AUTOGIRO left-aligned; the old layout has its write date there."""
  return line.startswith("01") and js_trim(field(line, 3, 22)) == "AUTOGIRO"


def _is_old_layout_opening(line: str) -> bool:
  return line.startswith("01") and (field(line, 11, 18) == "AUTOGIRO" or field(line, 25, 33) == "AG-MEDAVI")


def _is_register_record(line: str) -> bool:
  """A register record: digits up to position 58, type in 39 and status in 58 each 1 or 2."""
  return re.match(r"[0-9]{58}", line) is not None and field(line, 39, 39) in ("1", "2") and field(line, 58, 58) in ("1", "2")


def detect_autogiro_report(content: str) -> AutogiroReportDetection | None:
  """Which Autogiro report a file is; None when it is none (a BG Max file, a bank statement)."""
  records, _ = _unsealed(content)
  if not records:
    return None
  first = records[0].text
  if first.startswith("51") and js_trim(field(first, 25, 44)) == "AG-EMEDGIV":
    return AutogiroReportDetection("internet_bank_mandates")
  if _is_new_layout_opening(first):
    label = js_trim(field(first, 45, 64))
    if label.startswith("BET. SPEC"):
      return AutogiroReportDetection("payment_specification")
    if label == "AG-MEDAVI":
      return AutogiroReportDetection("mandate_notice")
    if label == "AVVISADE BET UPPDR":
      return AutogiroReportDetection("rejected_payments")
    return AutogiroReportDetection("unsupported", "other_report", label or None)
  if _is_old_layout_opening(first):
    return AutogiroReportDetection("unsupported", "old_layout")
  if all(_is_register_record(r.text) for r in records):
    return AutogiroReportDetection("mandate_register")
  return None


def _opening(rec: NumberedRecord, issues: list[AutogiroIssue]) -> tuple[int, str | None, str | None, str | None] | None:
  """A new-layout TK01 as AutogiroSectionHeader's fields; None, with an issue, for another. Betalningsspecifikation stamps
  date and time in 25-44 (ÅÅÅÅMMDDTTmmSSNNNNNN); its first 8 are the date as in the others."""
  if not _is_new_layout_opening(rec.text):
    issues.append(_error(rec.line, "Öppningsposten är inte i Bankgirots nya fillayout."))
    return None
  return rec.line, read_number(field(rec.text, 65, 70)), read_bankgiro(field(rec.text, 71, 80)), read_date(field(rec.text, 25, 32))


def _count(value: str) -> int | None:
  n = read_number(value)
  return None if n is None else int(n)


def _kronor(ore: int) -> Decimal:
  return Decimal(ore) / 100


# -- Betalningsspecifikation (8.2) --


@dataclass(frozen=True, slots=True)
class AutogiroPaymentLine:
  line: int
  date: str | None
  """The payment day, YYYY-MM-DD."""
  payer_number: str | None
  amount: Decimal
  """Kronor."""
  reference: str | None
  """The payee's own reference, as written in the payment file: the invoice's OCR."""
  status: str
  """Betalningsstatuskod (PAYMENT_STATUS_CODES): '0' done; '1', '2' and '9' stopped in the funds check."""
  completed: bool
  """True when the status is 0: the money moved."""


@dataclass(frozen=True, slots=True)
class AutogiroDeposit:
  line: int
  date: str | None
  """The day the deposit was credited, YYYY-MM-DD."""
  serial: str | None
  """Insättningslöpnummer, unique per bankgiro and year; None when no debit in it was completed."""
  bank_account: str | None
  """The payee's bank account the deposit went to: clearing number and account, digits only."""
  amount: Decimal
  """Kronor: the sum of the completed debits."""
  balanced: bool
  """False when the completed debits do not add up to the deposit record: never settle from it."""
  debits: list[AutogiroPaymentLine]
  """Completed and stopped debits, in file order."""


@dataclass(frozen=True, slots=True)
class AutogiroPayoutBatch:
  line: int
  date: str | None
  serial: str | None
  bank_account: str | None
  amount: Decimal
  balanced: bool
  payouts: list[AutogiroPaymentLine]


@dataclass(frozen=True, slots=True)
class AutogiroRefund:
  line: int
  date: str | None
  """The day the payer got the money back, YYYY-MM-DD."""
  amount: Decimal
  """Kronor, from the withdrawal record (TK17)."""
  payer_number: str | None
  original_date: str | None
  original_amount: Decimal
  original_reference: str | None
  reason_code: str | None
  """Återbetalningskod (REFUND_REASON_CODES)."""


@dataclass(slots=True)
class AutogiroPaymentSpecificationSection(AutogiroSectionHeader):
  deposits: list[AutogiroDeposit] = dataclasses.field(default_factory=list)
  payout_batches: list[AutogiroPayoutBatch] = dataclasses.field(default_factory=list)
  refunds: list[AutogiroRefund] = dataclasses.field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AutogiroPaymentSpecification:
  sealed: bool
  sections: list[AutogiroPaymentSpecificationSection]
  issues: list[AutogiroIssue]
  kind: Literal["payment_specification"] = "payment_specification"


def _payment_line(rec: NumberedRecord) -> tuple[AutogiroPaymentLine, int] | None:
  """A TK82 or TK32 in Betalningsspecifikation, with its öre; None when its amount is not numeric."""
  ore = read_ore(field(rec.text, 32, 43))
  if ore is None:
    return None
  status = js_trim(field(rec.text, 80, 80))
  line = AutogiroPaymentLine(
    line=rec.line,
    date=read_date(field(rec.text, 3, 10)),
    payer_number=read_number(field(rec.text, 16, 31)),
    amount=_kronor(ore),
    reference=read_text(field(rec.text, 54, 69)),
    status=status,
    completed=status == "0",
  )
  return line, ore


@dataclass(slots=True)
class _BatchDraft:
  line: int
  date: str | None
  serial: str | None
  bank_account: str | None
  ore: int
  count: int
  lines: list[tuple[AutogiroPaymentLine, int]] = dataclasses.field(default_factory=list)


def _batch_record(rec: NumberedRecord) -> _BatchDraft | None:
  """A TK15, TK16 or TK17: positions 3-37 account, 38-45 date, 46-50 serial, 51-68 amount, 72-79 count."""
  ore, count = read_ore(field(rec.text, 51, 68)), _count(field(rec.text, 72, 79))
  if ore is None or count is None:
    return None
  account, serial = read_number(field(rec.text, 3, 37)), read_number(field(rec.text, 46, 50))
  return _BatchDraft(
    line=rec.line,
    date=read_date(field(rec.text, 38, 45)),
    serial=field(rec.text, 46, 50) if serial and serial != "0" else None,
    bank_account=account if account and account != "0" else None,
    ore=ore,
    count=count,
  )


def _batch_balanced(batch: _BatchDraft, what: str, issues: list[AutogiroIssue]) -> bool:
  """Closes a deposit or payout batch: its completed lines must add up to the batch record in öre and count."""
  completed = [ore for line, ore in batch.lines if line.completed]
  balanced = sum(completed) == batch.ore and len(completed) == batch.count
  if not balanced:
    seen, stated = f"{len(completed)} st, {sum(completed)} öre", f"{batch.count} st, {batch.ore} öre"
    issues.append(_error(batch.line, f"{what} stämmer inte med sina genomförda betalningar ({seen} mot {stated})."))
  return balanced


@dataclass(slots=True)
class _SpecificationTally:
  deposits: int = 0
  debits: int = 0
  payout_batches: int = 0
  payouts: int = 0
  refund_withdrawals: int = 0
  refunds: int = 0


def _flush_batch(section: AutogiroPaymentSpecificationSection, batch: tuple[str, _BatchDraft] | None, issues: list[AutogiroIssue]) -> None:
  if batch is None:
    return
  tk, draft = batch
  lines = [line for line, _ in draft.lines]
  head = (draft.line, draft.date, draft.serial, draft.bank_account, _kronor(draft.ore))
  if tk == "15":
    section.deposits.append(AutogiroDeposit(*head, _batch_balanced(draft, "Insättningen", issues), lines))
  else:
    section.payout_batches.append(AutogiroPayoutBatch(*head, _batch_balanced(draft, "Uttaget", issues), lines))


def _check_specification_end(rec: NumberedRecord, section: AutogiroPaymentSpecificationSection, tally: _SpecificationTally) -> list[AutogiroIssue]:
  completed_debits = sum(line.completed for d in section.deposits for line in d.debits)
  completed_payouts = sum(line.completed for b in section.payout_batches for line in b.payouts)
  checks: list[tuple[str, int | None, list[int]]] = [
    ("insättningsposter", _count(field(rec.text, 15, 20)), [tally.deposits]),
    ("inbetalningsposter", _count(field(rec.text, 21, 32)), [completed_debits, tally.debits]),
    ("uttagsposter", _count(field(rec.text, 33, 38)), [tally.payout_batches]),
    ("utbetalningsposter", _count(field(rec.text, 39, 50)), [completed_payouts, tally.payouts]),
    ("uttagsposter för återbetalning", _count(field(rec.text, 51, 56)), [tally.refund_withdrawals]),
    ("återbetalningsposter", _count(field(rec.text, 57, 68)), [tally.refunds]),
  ]
  return [
    _warning(rec.line, f"Slutposten anger {stated} {what}, filen innehåller {seen[-1]}.")
    for what, stated, seen in checks
    if stated is not None and stated not in seen
  ]


def parse_payment_specification(content: str) -> AutogiroPaymentSpecification:
  records, sealed = _unsealed(content)
  issues: list[AutogiroIssue] = []
  sections: list[AutogiroPaymentSpecificationSection] = []
  section: AutogiroPaymentSpecificationSection | None = None
  # The open TK15 or TK16 with its transaction code, and the open TK17 (its date and öre).
  batch: tuple[str, _BatchDraft] | None = None
  refund: _BatchDraft | None = None
  tally = _SpecificationTally()

  for rec in records:
    tk = rec.text[:2]
    if tk == "01":
      if section is not None:
        issues.append(_error(rec.line, _NEW_SECTION))
        _flush_batch(section, batch, issues)
        batch = None
        sections.append(section)
      head = _opening(rec, issues)
      section = AutogiroPaymentSpecificationSection(*head) if head else None
      if section is not None:
        tally = _SpecificationTally()
      continue
    if section is None:
      issues.append(_error(rec.line, _OUTSIDE_SECTION))
      continue
    if tk in ("15", "16", "17", "77", "09"):
      _flush_batch(section, batch, issues)
      batch = None
    if tk in ("15", "16"):
      draft = _batch_record(rec)
      if draft is None:
        issues.append(_error(rec.line, f"{'Insättningsposten' if tk == '15' else 'Uttagsposten'} har inget giltigt belopp eller antal."))
        continue
      batch = (tk, draft)
      if tk == "15":
        tally.deposits += 1
      else:
        tally.payout_batches += 1
    elif tk in ("82", "32"):
      if batch is None or batch[0] != ("15" if tk == "82" else "16"):
        message = "Inbetalningsposten ligger inte under en insättningspost." if tk == "82" else "Utbetalningsposten ligger inte under en uttagspost."
        issues.append(_error(rec.line, message))
        continue
      line = _payment_line(rec)
      if line is None:
        issues.append(_error(rec.line, "Betalningsposten har inget giltigt belopp."))
        continue
      bankgiro = read_bankgiro(field(rec.text, 44, 53))
      if bankgiro and section.bankgiro and bankgiro != section.bankgiro:
        issues.append(_warning(rec.line, "Betalningsposten gäller ett annat bankgironummer än avsnittet."))
      batch[1].lines.append(line)
      if tk == "82":
        tally.debits += 1
      else:
        tally.payouts += 1
    elif tk == "17":
      refund = _batch_record(rec)
      if refund is None:
        issues.append(_error(rec.line, "Uttagsposten för återbetalning har inget giltigt belopp."))
      else:
        tally.refund_withdrawals += 1
    elif tk == "77":
      tally.refunds += 1
      if refund is None:
        issues.append(_error(rec.line, "Återbetalningsposten saknar sin uttagspost."))
        continue
      section.refunds.append(
        AutogiroRefund(
          line=rec.line,
          date=read_date(field(rec.text, 70, 77)) or refund.date,
          amount=_kronor(refund.ore),
          payer_number=read_number(field(rec.text, 16, 31)),
          original_date=read_date(field(rec.text, 3, 10)),
          original_amount=read_amount(field(rec.text, 32, 43)) or Decimal(0),
          original_reference=read_text(field(rec.text, 54, 69)),
          reason_code=read_text(field(rec.text, 78, 79)),
        )
      )
      refund = None
    elif tk == "09":
      issues.extend(_check_specification_end(rec, section, tally))
      sections.append(section)
      section = None
  if section is not None:
    _flush_batch(section, batch, issues)
    issues.append(_error(0, _NO_END_RECORD))
    sections.append(section)
  return AutogiroPaymentSpecification(sealed, sections, issues)


# -- Medgivandeavisering (8.3) --


@dataclass(frozen=True, slots=True)
class AutogiroMandateNotice:
  line: int
  payer_number: str | None
  bank_account: AutogiroBankAccount | None
  """The payer's account, when the notice carries it (information codes 04, 05, 42, 43, 46)."""
  identity_number: str | None
  """12-digit personnummer or 10-digit organisationsnummer; None when not given."""
  information_code: str | None
  """Informationskod: what the record is about (MANDATE_INFORMATION_CODES)."""
  comment_code: str | None
  """Kommentarskod: the outcome or reason (MANDATE_COMMENT_CODES)."""
  information: str | None
  comment: str | None
  action_date: str | None
  """The day Bankgirot acted, YYYY-MM-DD."""


@dataclass(slots=True)
class AutogiroMandateNoticeSection(AutogiroSectionHeader):
  mandates: list[AutogiroMandateNotice] = dataclasses.field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AutogiroMandateNoticeReport:
  sealed: bool
  sections: list[AutogiroMandateNoticeSection]
  issues: list[AutogiroIssue]
  kind: Literal["mandate_notice"] = "mandate_notice"


def parse_mandate_notice(content: str) -> AutogiroMandateNoticeReport:
  records, sealed = _unsealed(content)
  issues: list[AutogiroIssue] = []
  sections: list[AutogiroMandateNoticeSection] = []
  section: AutogiroMandateNoticeSection | None = None

  for rec in records:
    tk = rec.text[:2]
    if tk == "01":
      if section is not None:
        issues.append(_error(rec.line, _NEW_SECTION))
        sections.append(section)
      head = _opening(rec, issues)
      section = AutogiroMandateNoticeSection(*head) if head else None
    elif section is None:
      issues.append(_error(rec.line, _OUTSIDE_SECTION))
    elif tk == "73":
      information_code, comment_code = read_text(field(rec.text, 62, 63)), read_text(field(rec.text, 64, 65))
      section.mandates.append(
        AutogiroMandateNotice(
          line=rec.line,
          payer_number=read_number(field(rec.text, 13, 28)),
          bank_account=read_bank_account(field(rec.text, 29, 44)),
          identity_number=read_identity_number(field(rec.text, 45, 56)),
          information_code=information_code,
          comment_code=comment_code,
          information=MANDATE_INFORMATION_CODES.get(information_code) if information_code else None,
          comment=MANDATE_COMMENT_CODES.get(comment_code) if comment_code else None,
          action_date=read_date(field(rec.text, 66, 73)),
        )
      )
    elif tk == "09":
      stated = _count(field(rec.text, 15, 21))
      if stated is not None and stated != len(section.mandates):
        issues.append(_warning(rec.line, f"Slutposten anger {stated} poster, avsnittet innehåller {len(section.mandates)}."))
      sections.append(section)
      section = None
  if section is not None:
    issues.append(_error(0, _NO_END_RECORD))
    sections.append(section)
  return AutogiroMandateNoticeReport(sealed, sections, issues)


# -- Avvisade betalningar (8.4) --


@dataclass(frozen=True, slots=True)
class AutogiroRejectedPayment:
  line: int
  direction: Literal["debit", "payout"]
  """'debit' (TK82, a rejected withdrawal from the payer) or 'payout' (TK32)."""
  date: str | None
  payer_number: str | None
  amount: Decimal
  reference: str | None
  comment_code: str | None
  """Kommentarskod (REJECTION_COMMENT_CODES)."""
  comment: str | None


@dataclass(slots=True)
class AutogiroRejectedPaymentsSection(AutogiroSectionHeader):
  payments: list[AutogiroRejectedPayment] = dataclasses.field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AutogiroRejectedPaymentsReport:
  sealed: bool
  sections: list[AutogiroRejectedPaymentsSection]
  issues: list[AutogiroIssue]
  kind: Literal["rejected_payments"] = "rejected_payments"


def parse_rejected_payments(content: str) -> AutogiroRejectedPaymentsReport:
  records, sealed = _unsealed(content)
  issues: list[AutogiroIssue] = []
  sections: list[AutogiroRejectedPaymentsSection] = []
  section: AutogiroRejectedPaymentsSection | None = None
  # Count and öre per transaction code, in the end record's order: payouts, then debits.
  sums: dict[str, tuple[int, int]] = {"32": (0, 0), "82": (0, 0)}

  for rec in records:
    tk = rec.text[:2]
    if tk == "01":
      if section is not None:
        issues.append(_error(rec.line, _NEW_SECTION))
        sections.append(section)
      head = _opening(rec, issues)
      section = AutogiroRejectedPaymentsSection(*head) if head else None
      if section is not None:
        sums = {"32": (0, 0), "82": (0, 0)}
    elif section is None:
      issues.append(_error(rec.line, _OUTSIDE_SECTION))
    elif tk in ("82", "32"):
      # Avvisade betalningar has no reserve at 15: the payer number starts at 15, one position before the specification's.
      ore = read_ore(field(rec.text, 31, 42))
      if ore is None:
        issues.append(_error(rec.line, "Betalningsposten har inget giltigt belopp."))
        continue
      comment_code = read_text(field(rec.text, 59, 60))
      section.payments.append(
        AutogiroRejectedPayment(
          line=rec.line,
          direction="debit" if tk == "82" else "payout",
          date=read_date(field(rec.text, 3, 10)),
          payer_number=read_number(field(rec.text, 15, 30)),
          amount=_kronor(ore),
          reference=read_text(field(rec.text, 43, 58)),
          comment_code=comment_code,
          comment=REJECTION_COMMENT_CODES.get(comment_code) if comment_code else None,
        )
      )
      count, total = sums[tk]
      sums[tk] = (count + 1, total + ore)
    elif tk == "09":
      stated = {
        "32": (_count(field(rec.text, 15, 20)), read_ore(field(rec.text, 21, 32))),
        "82": (_count(field(rec.text, 33, 38)), read_ore(field(rec.text, 39, 50))),
      }
      if stated != sums:
        issues.append(_error(rec.line, "Slutpostens antal eller summor stämmer inte med avsnittets betalningar."))
      sections.append(section)
      section = None
  if section is not None:
    issues.append(_error(0, _NO_END_RECORD))
    sections.append(section)
  return AutogiroRejectedPaymentsReport(sealed, sections, issues)


# -- Medgivanden via Internetbanken (8.6) --

type InternetBankMessageType = Literal["new", "reminder_1", "reminder_2"]


@dataclass(slots=True)
class AutogiroInternetBankMandate:
  line: int
  payer_number: str | None
  """The payer number the payer typed in its internet bank: check it before approving."""
  bank_account: AutogiroBankAccount | None
  identity_number: str | None
  message_type: InternetBankMessageType | None
  """Meddelandetyp: 'new', or Bankgirot's first or second reminder that the mandate still waits for an answer."""
  information: str | None = None
  """Särskild information from the payer (TK53), free text."""
  name_and_address: list[str] = dataclasses.field(default_factory=list)
  """Name and address lines (TK54, TK55), blank lines dropped."""
  postal_code: str | None = None
  city: str | None = None
  """Postort, or the country for a foreign address."""


@dataclass(frozen=True, slots=True)
class AutogiroInternetBankSection:
  line: int
  bankgiro: str | None
  written_on: str | None
  mandates: list[AutogiroInternetBankMandate]


@dataclass(frozen=True, slots=True)
class AutogiroInternetBankReport:
  sealed: bool
  sections: list[AutogiroInternetBankSection]
  issues: list[AutogiroIssue]
  kind: Literal["internet_bank_mandates"] = "internet_bank_mandates"


_MESSAGE_TYPES: dict[str, InternetBankMessageType] = {"0": "new", "1": "reminder_1", "2": "reminder_2"}


def _read_payer_details(rec: NumberedRecord, tk: str, mandate: AutogiroInternetBankMandate) -> None:
  if tk == "53":
    information = read_text(field(rec.text, 3, 38))
    if information:
      mandate.information = f"{mandate.information} {information}" if mandate.information else information
  elif tk == "56":
    postal = read_number(field(rec.text, 3, 7))
    mandate.postal_code = field(rec.text, 3, 7) if postal and postal != "0" else None
    mandate.city = read_text(field(rec.text, 8, 38))
  else:
    parts = (read_text(field(rec.text, 3, 38)), read_text(field(rec.text, 39, 74)))
    mandate.name_and_address.extend(part for part in parts if part)


def parse_internet_bank_mandates(content: str) -> AutogiroInternetBankReport:
  records, sealed = _unsealed(content)
  issues: list[AutogiroIssue] = []
  sections: list[AutogiroInternetBankSection] = []
  section: AutogiroInternetBankSection | None = None
  current: AutogiroInternetBankMandate | None = None

  for rec in records:
    tk = rec.text[:2]
    if tk == "51":
      if section is not None:
        issues.append(_error(rec.line, _NEW_SECTION))
        sections.append(section)
      section = AutogiroInternetBankSection(rec.line, read_bankgiro(field(rec.text, 15, 24)), read_date(field(rec.text, 3, 10)), [])
      current = None
    elif section is None:
      issues.append(_error(rec.line, _OUTSIDE_SECTION))
    elif tk == "52":
      current = AutogiroInternetBankMandate(
        line=rec.line,
        payer_number=read_number(field(rec.text, 13, 28)),
        bank_account=read_bank_account(field(rec.text, 29, 44)),
        identity_number=read_identity_number(field(rec.text, 45, 56)),
        message_type=_MESSAGE_TYPES.get(field(rec.text, 62, 62)),
      )
      section.mandates.append(current)
    elif tk in ("53", "54", "55", "56"):
      if current is None:
        issues.append(_error(rec.line, "Uppgiften saknar sin medgivandepost (TK52)."))
      else:
        _read_payer_details(rec, tk, current)
    elif tk == "59":
      stated = _count(field(rec.text, 15, 21))
      if stated is not None and stated != len(section.mandates):
        issues.append(_warning(rec.line, f"Slutposten anger {stated} poster, avsnittet innehåller {len(section.mandates)} medgivanden."))
      sections.append(section)
      section = None
      current = None
  if section is not None:
    issues.append(_error(0, "Filen slutar utan slutpost (TK59)."))
    sections.append(section)
  return AutogiroInternetBankReport(sealed, sections, issues)


# -- Utdrag ur Medgivanderegistret (8.8) --


@dataclass(frozen=True, slots=True)
class AutogiroRegisteredMandate:
  line: int
  bankgiro: str | None
  identity_number: str | None
  payer_number: str | None
  initiated_by: Literal["payee", "internet_bank"]
  """Medgivandetyp: 'payee' (1, set up by the payee) or 'internet_bank' (2, signed by the payer in its internet bank)."""
  last_activity_year: str | None
  """Senaste aktivitetsår, ÅÅ as given."""
  created_on: str | None
  changed_on: str | None
  status: Literal["approved", "pending"]
  """'approved' (1, godkänt för Autogiro) or 'pending' (2, under förfrågan)."""
  bank_account: AutogiroBankAccount | None
  """The account debited; None when the payer pays from its bankgiro."""


@dataclass(frozen=True, slots=True)
class AutogiroMandateRegister:
  sealed: bool
  mandates: list[AutogiroRegisteredMandate]
  issues: list[AutogiroIssue]
  kind: Literal["mandate_register"] = "mandate_register"


def parse_mandate_register(content: str) -> AutogiroMandateRegister:
  """Bankgirot's extract of every mandate it holds for the payee: the way to bring existing mandates along."""
  records, sealed = _unsealed(content)
  issues: list[AutogiroIssue] = []
  mandates: list[AutogiroRegisteredMandate] = []
  for rec in records:
    if not _is_register_record(rec.text):
      issues.append(_error(rec.line, "Raden är ingen registerpost ur medgivanderegistret."))
      continue
    mandates.append(
      AutogiroRegisteredMandate(
        line=rec.line,
        bankgiro=read_bankgiro(field(rec.text, 1, 10)),
        identity_number=read_identity_number(field(rec.text, 11, 22)),
        payer_number=read_number(field(rec.text, 23, 38)),
        initiated_by="payee" if field(rec.text, 39, 39) == "1" else "internet_bank",
        last_activity_year=read_text(field(rec.text, 40, 41)),
        created_on=read_date(field(rec.text, 42, 49)),
        # Never changed is all zeros, which is no date.
        changed_on=read_date(field(rec.text, 50, 57)),
        status="approved" if field(rec.text, 58, 58) == "1" else "pending",
        bank_account=read_bank_account(field(rec.text, 65, 80)),
      )
    )
  return AutogiroMandateRegister(sealed, mandates, issues)


type AutogiroReport = (
  AutogiroPaymentSpecification | AutogiroMandateNoticeReport | AutogiroRejectedPaymentsReport | AutogiroInternetBankReport | AutogiroMandateRegister
)


def parse_autogiro_report(content: str) -> tuple[AutogiroReport | None, AutogiroReportDetection | None]:
  """Reads any report v1 understands; None with the detection when the file is not one (old layout, other report, no Autogiro
  file)."""
  detection = detect_autogiro_report(content)
  match detection.kind if detection else None:
    case "payment_specification":
      return parse_payment_specification(content), detection
    case "mandate_notice":
      return parse_mandate_notice(content), detection
    case "rejected_payments":
      return parse_rejected_payments(content), detection
    case "internet_bank_mandates":
      return parse_internet_bank_mandates(content), detection
    case "mandate_register":
      return parse_mandate_register(content), detection
    case _:
      return None, detection
