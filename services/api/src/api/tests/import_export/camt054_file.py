"""Synthetic camt.054 notifications, built element by element from the banks' published mappings of BG Max to camt.054 (port of
src/lib/import/camt054/__tests__/camt054-fixture.ts; see api.sie.camt054.parser). Every number here is made up: bankgiro numbers
carry a valid Luhn check digit and nothing else, and the IBAN is the format's textbook example."""

from collections.abc import Sequence
from dataclasses import dataclass

from api.tests.import_export.bgmax_file import OWN_BG_DIGITS, PAYER_BG_DIGITS

OWN_IBAN = "SE4550000000058398257466"
OWN_BBAN = "50000000058398257466"
"""The same account as a clearing number and account number, the way a BBAN prints it."""


def _el(name: str, body: str | None) -> str:
  return f"<{name}>{body}</{name}>" if body else ""


def _money(name: str, amount: str | None, currency: str) -> str:
  return f'<{name} Ccy="{currency}">{amount}</{name}>' if amount else ""


def _giro_account(name: str, digits: str | None) -> str:
  return _el(name, _el("Id", _el("Othr", _el("Id", digits) + _el("SchmeNm", _el("Prtry", "BGNR"))))) if digits else ""


@dataclass(frozen=True)
class Structured:
  """`ocr`: <CdtrRefInf><Ref>; `number`: <RfrdDocInf><Nb>, with the type `code` when it carries one; `remitted` and
  `credit_note`: the amounts of <RfrdDocAmt>."""

  ocr: str | None = None
  number: str | None = None
  code: str | None = None
  remitted: str | None = None
  credit_note: str | None = None

  def xml(self, currency: str) -> str:
    kind = _el("Tp", _el("CdOrPrtry", _el("Cd", self.code)))
    document_ = _el("RfrdDocInf", kind + _el("Nb", self.number)) if self.number else ""
    amounts = _el("RfrdDocAmt", _money("RmtdAmt", self.remitted, currency) + _money("CdtNoteAmt", self.credit_note, currency))
    creditor = _el("CdtrRefInf", _el("Tp", _el("CdOrPrtry", _el("Cd", "SCOR"))) + _el("Ref", self.ocr)) if self.ocr else ""
    return _el("Strd", document_ + amounts + creditor)


def payment(
  amount: str | None,
  *structured: Structured,
  own_amount: str | None = None,
  indicator: str | None = None,
  currency: str = "SEK",
  clearing_ref: str | None = None,
  servicer_ref: str | None = None,
  payment_info_id: str | None = None,
  payer_name: str | None = None,
  party: bool = False,
  payer_org: str | None = None,
  payer_bankgiro: str | None = None,
  payer_iban: str | None = None,
  receiver_bankgiro: str | None = OWN_BG_DIGITS,
  unstructured: Sequence[str] = (),
  additional: Sequence[str] = (),
) -> str:
  """`amount` is <AmtDtls><TxAmt><Amt> (None leaves <AmtDtls> out), `own_amount` the <Amt> directly under <TxDtls> and `party`
  puts the payer in <Dbtr><Pty> (both camt.054.001.08)."""
  refs = _el("Refs", _el("AcctSvcrRef", servicer_ref) + _el("PmtInfId", payment_info_id) + _el("ClrSysRef", clearing_ref))
  own = _money("Amt", own_amount, currency) + _el("CdtDbtInd", indicator)
  amounts = _el("AmtDtls", _el("InstdAmt", _money("Amt", amount, currency)) + _el("TxAmt", _money("Amt", amount, currency)))
  organisation = _el("Id", _el("OrgId", _el("Othr", _el("Id", payer_org))))
  address = _el("PstlAdr", _el("StrtNm", "Provgatan 1") + _el("PstCd", "11122") + _el("TwnNm", "PROVSTAD"))
  person = _el("Nm", payer_name) + address + organisation
  debtor = _el("Dbtr", _el("Pty", person) if party else person) if payer_name or payer_org else ""
  debtor_account = _el("DbtrAcct", _el("Id", _el("IBAN", payer_iban))) or _giro_account("DbtrAcct", payer_bankgiro)
  parties = _el("RltdPties", debtor + debtor_account + _giro_account("CdtrAcct", receiver_bankgiro))
  texts = [_el("Ustrd", line) for line in unstructured], [s.xml(currency) for s in structured], [_el("AddtlRmtInf", line) for line in additional]
  remittance = _el("RmtInf", "".join(part for parts in texts for part in parts))
  return _el("TxDtls", refs + own + amounts + parties + remittance)


def _dated(name: str, value: str | None) -> str:
  return _el(name, _el("DtTm" if "T" in value else "Dt", value)) if value else ""


def entry(
  amount: str,
  day: str,
  *payments: str,
  value_date: str | None = None,
  currency: str = "SEK",
  indicator: str = "CRDT",
  status: str = "BOOK",
  wrapped: bool = False,
  reversal: str | None = None,
  batch_id: str | None = None,
  batch_count: int | None = None,
) -> str:
  """`day` is written as <Dt>, with a 'T' as <DtTm>; `wrapped` writes the status as <Sts><Cd> (camt.054.001.08); `reversal` is
  <RvslInd> as written."""
  batch = _el("Btch", _el("MsgId", batch_id) + _el("NbOfTxs", None if batch_count is None else str(batch_count)))
  family = _el("Cd", "PMNT") + _el("Fmly", _el("Cd", "RCDT") + _el("SubFmlyCd", "DMCT"))
  return _el(
    "Ntry",
    "".join(
      [
        _el("NtryRef", "1"),
        _money("Amt", amount, currency),
        _el("CdtDbtInd", indicator),
        _el("RvslInd", reversal),
        _el("Sts", _el("Cd", status) if wrapped else status),
        _dated("BookgDt", day),
        _dated("ValDt", value_date),
        _el("AcctSvcrRef", "00108"),
        _el("BkTxCd", _el("Domn", family)),
        _el("NtryDtls", batch + "".join(payments)),
      ]
    ),
  )


def notification(
  *entries: str, iban: str | None = OWN_IBAN, bban: str | None = None, giro_typed: str | None = None, owner: tuple[str, str] | None = None
) -> str:
  """The account: an IBAN by default; `bban` writes a domestic number, `giro_typed` types the account BGNR with the bankgiro as its
  name ('' for no name). `owner`: the account owner's name and organisation number."""
  id_ = _el("Id", _el("Othr", _el("Id", bban) + _el("SchmeNm", _el("Cd", "BBAN")))) if bban else _el("Id", _el("IBAN", iban))
  typed = "" if giro_typed is None else _el("Tp", _el("Prtry", "BGNR")) + _el("Nm", giro_typed)
  owned = _el("Ownr", _el("Nm", owner[0]) + _el("Id", _el("OrgId", _el("Othr", _el("Id", owner[1]))))) if owner else ""
  account = _el("Acct", id_ + typed + _el("Ccy", "SEK") + owned) if id_ or typed else ""
  return _el("Ntfctn", _el("Id", "NTF-1") + _el("CreDtTm", "2026-12-01T06:00:00") + account + "".join(entries))


def document(*notifications: str, version: str = "02") -> str:
  header = _el("GrpHdr", _el("MsgId", "MSG-1") + _el("CreDtTm", "2026-12-01T06:00:00"))
  return "\n".join(
    [
      '<?xml version="1.0" encoding="UTF-8"?>',
      f'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.054.001.{version}">',
      _el("BkToCstmrDbtCdtNtfctn", header + "".join(notifications)),
      "</Document>",
    ]
  )


def december_file() -> str:
  """A day's notification as Handelsbanken's mapping writes it: one entry, three payments (an OCR, an invoice number with a
  message, a payer with an organisation number and no reference), the receiving bankgiro on each."""
  payments = [
    payment("500.00", Structured(ocr="10017"), clearing_ref="492950108394", payer_name="Kund AB", payer_bankgiro=PAYER_BG_DIGITS),
    payment(
      "750.00",
      Structured(number="1004", code="CINV", remitted="750.00"),
      clearing_ref="492950108395",
      payer_name="Fjärde Kunden AB",
      unstructured=["Faktura 1004"],
    ),
    payment("250.00", clearing_ref="492950108396", payer_name="Bolaget i Norr AB", payer_org="559123-4567"),
  ]
  return document(notification(entry("1500.00", "2026-12-01", *payments, value_date="2026-12-01")))
