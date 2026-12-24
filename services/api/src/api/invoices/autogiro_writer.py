"""src/lib/invoices/autogiro/writer.ts (ported early by invoicing.api.15): files to Bankgirot for Autogiro, mandates
(medgivandeunderlag) and debits (betalningsunderlag).

Source: Bankgirot, "Bg Autogiro Teknisk manual" (november 2021), chapter 7. A file is one or more sections; a section is an
opening record (TK01: write date, layout name AUTOGIRO, the payee's Kundnummer and bankgiro) followed by its records. Files
to Bankgirot have no end record. What v1 writes:

- TK04 new mandate (or the answer to a mandate a payer signed in the internet bank: blank approves, "AV" rejects), TK03
  cancel a mandate.
- TK82 one debit (inbetalning) on a payment day, period code 0 ("En gång"): every invoice is its own debit, so Bankgirot's
  self-renewing orders, payouts (TK32) and cancellation by file (TK23-TK29) are not written.

Bankgirot handles a file in the order it arrives; a mandate must be sent before payments on it, and changes to a payment not
on the same day as the payment (6.1.1). The seal goes on afterwards (autogiro_seal.py).
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.invoices.autogiro_records import (
  LINE_END,
  AutogiroBankAccount,
  AutogiroFormatError,
  alpha,
  blank,
  numeric,
  record,
  write_amount,
  write_bankgiro,
  write_date,
)

_PAYEE_BANKGIRO = "Betalningsmottagarens bankgironummer"


@dataclass(frozen=True, slots=True)
class AutogiroPayee:
  customer_number: str
  """The payee's Kundnummer at Bankgirot, from its Autogiro agreement (up to 6 digits)."""
  bankgiro: str
  """The bankgiro the debits are credited to."""


@dataclass(frozen=True, slots=True)
class AutogiroIdentity:
  kind: Literal["person", "organisation"]
  number: str
  """ÅÅÅÅMMDDNNNN for a person, 10 digits for an organisation."""


@dataclass(frozen=True, slots=True)
class NewMandate:
  """A mandate on the payer's bank account (paper form or the payee's own web form)."""

  payer_number: str
  account: AutogiroBankAccount
  identity: AutogiroIdentity


@dataclass(frozen=True, slots=True)
class NewMandateOnBankgiro:
  """A mandate on the payer's bankgiro: the payer number is that bankgiro."""

  payer_bankgiro: str


@dataclass(frozen=True, slots=True)
class InternetBankAnswer:
  """The answer to a mandate the payer signed in its internet bank (Medgivanden via Internetbanken)."""

  payer_number: str
  account: AutogiroBankAccount
  identity: AutogiroIdentity
  approve: bool


@dataclass(frozen=True, slots=True)
class CancelMandate:
  payer_number: str


type MandateInstruction = NewMandate | NewMandateOnBankgiro | InternetBankAnswer | CancelMandate


@dataclass(frozen=True, slots=True)
class AutogiroDebit:
  date: str
  """The payment day, YYYY-MM-DD; Bankgirot debits on the next bank day when it is not one."""
  payer_number: str
  amount: Decimal | float
  """SEK, positive."""
  reference: str
  """The payee's own reference on the debit (up to 16 characters), returned in every report: the invoice's OCR."""


def _opening(payee: AutogiroPayee, written_on: str) -> str:
  return record(
    [
      "01",
      write_date(written_on, "Skrivdag"),
      "AUTOGIRO",
      blank(44),
      numeric(payee.customer_number, 6, "Kundnummer"),
      write_bankgiro(payee.bankgiro, _PAYEE_BANKGIRO),
      blank(2),
    ]
  )


def _payer_number(value: str) -> str:
  return numeric(value, 16, "Betalarnummer")


def _bank_account(account: AutogiroBankAccount) -> str:
  if not re.fullmatch(r"[0-9]{4}", account.clearing):
    raise AutogiroFormatError("Clearingnumret ska vara 4 siffror.", "Clearingnummer")
  return account.clearing + numeric(account.number, 12, "Kontonummer")


def _identity(value: AutogiroIdentity) -> str:
  if value.kind == "person":
    if not re.fullmatch(r"[0-9]{12}", value.number):
      raise AutogiroFormatError("Personnumret ska vara 12 siffror (ÅÅÅÅMMDDNNNN).", "Personnummer")
    return value.number
  if not re.fullmatch(r"[0-9]{10}", value.number):
    raise AutogiroFormatError("Organisationsnumret ska vara 10 siffror.", "Organisationsnummer")
  return f"00{value.number}"


def _mandate_record(bankgiro: str, instruction: MandateInstruction) -> str:
  match instruction:
    case CancelMandate():
      return record(["03", bankgiro, _payer_number(instruction.payer_number), blank(52)])
    case NewMandateOnBankgiro():
      return record(["04", bankgiro, _payer_number(write_bankgiro(instruction.payer_bankgiro, "Betalarens bankgironummer")), blank(52)])
    case NewMandate() | InternetBankAnswer():
      rejected = isinstance(instruction, InternetBankAnswer) and not instruction.approve
      return record(
        [
          "04",
          bankgiro,
          _payer_number(instruction.payer_number),
          _bank_account(instruction.account),
          _identity(instruction.identity),
          blank(20),
          "AV" if rejected else blank(2),
          blank(2),
        ]
      )


def mandate_section(payee: AutogiroPayee, written_on: str, instructions: Sequence[MandateInstruction]) -> list[str]:
  """A mandate section (medgivandeunderlag): TK01 and one record per instruction."""
  if not instructions:
    raise AutogiroFormatError("Medgivandeunderlaget innehåller inga medgivanden.", "medgivanden")
  bankgiro = write_bankgiro(payee.bankgiro, _PAYEE_BANKGIRO)
  return [_opening(payee, written_on), *(_mandate_record(bankgiro, i) for i in instructions)]


def debit_section(payee: AutogiroPayee, written_on: str, debits: Sequence[AutogiroDebit]) -> list[str]:
  """A payment section (betalningsunderlag): TK01 and one TK82 per debit. No debit may fall before the write date."""
  if not debits:
    raise AutogiroFormatError("Betalningsunderlaget innehåller inga betalningar.", "betalningar")
  bankgiro = write_bankgiro(payee.bankgiro, _PAYEE_BANKGIRO)
  records = [_opening(payee, written_on)]
  for debit in debits:
    day = write_date(debit.date, "Betalningsdag")
    if debit.date < written_on:
      raise AutogiroFormatError("Betalningsdagen har redan passerat.", "Betalningsdag")
    records.append(
      record(
        [
          "82",
          day,
          "0",
          blank(3),
          blank(1),
          _payer_number(debit.payer_number),
          write_amount(debit.amount, "Belopp"),
          bankgiro,
          alpha(debit.reference, 16, "Referens"),
          blank(11),
        ]
      )
    )
  return records


def autogiro_file(sections: Sequence[Sequence[str]]) -> str:
  """The file: its sections' records, each ended with <CRLF>. Encode it with encode_autogiro_file before upload."""
  return "".join(r + LINE_END for section in sections for r in section)


def encode_autogiro_file(content: str) -> bytes:
  """The file's bytes in ISO 8859-1, the character set Bankgirot recommends for ASCII files (6.1.4). A character outside it
  keeps its low byte, as Node's 'latin1' does."""
  return bytes(ord(ch) & 0xFF for ch in content)
