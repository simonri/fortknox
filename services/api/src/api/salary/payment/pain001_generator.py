"""pain.001.001.03 (ISO 20022) for a Swedish domestic salary batch (port of
src/lib/salary/payment/pain001-generator.ts, ported early by salary.api.01). Byte-for-byte the TS's output, pinned
by tests/parity/salary/pain001.expected.json.gz.

Dialect: Swedish DOMESTIC salary credit transfers per the Swedish Common Interpretation of ISO 20022 (Svenska
Bankföreningen, Appendix 1, Example 4: Salaries), cross-checked against Nordea's pain.001 examples. Salary batches are
marked only with CtgyPurp SALA (no SvcLvl); no remittance information; the employee account is addressed
domestically (clearing in CdtrAgt under SESBA, account without clearing in CdtrAcct/Othr with SchmeNm BBAN). MsgId,
PmtInfId, InstrId and EndToEndId are Max35Text: bases are truncated so suffixes always fit.

Per BFL the file is räkenskapsinformation (underlag) linked to the salary journal entry, subject to 7-year retention.
"""

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, TypedDict

from api.common.xml import escape_xml
from api.money import js_math_round, to_double
from api.salary.payment.bank_account import payee_account_parts


class Pain001CompanyData(TypedDict):
  name: str
  orgNumber: str
  iban: str
  bic: str


class Pain001Options(TypedDict):
  messageId: str
  paymentDate: str
  periodLabel: str


def _now_iso() -> str:
  """`new Date().toISOString()` without the milliseconds (the CreDtTm)."""
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S") + "Z"


def js_to_fixed2(value: float) -> str:
  """`Number.prototype.toFixed(2)` of a double that is already a whole number of öre over 100.

  toFixed rounds the exact binary value half-up; for a Math.round(x * 100) / 100 result the öre value is an integer
  and the double is that integer over 100, so formatting the integer öre reproduces it exactly.
  """
  if value != value or value in (float("inf"), float("-inf")):
    return "NaN" if value != value else ("Infinity" if value > 0 else "-Infinity")
  if abs(value) >= 1e21:
    return repr(value)
  ore = round(value * 100)
  sign = "-" if ore < 0 else ""
  ore = abs(ore)
  return f"{sign}{ore // 100}.{ore % 100:02d}"


def format_decimal(amount: Any) -> str:
  """`(Math.round(amount * 100) / 100).toFixed(2)`: ISO 20022 wants a dot separator and two decimals."""
  return js_to_fixed2(js_math_round(to_double(amount) * 100) / 100)


def max35(value: str) -> str:
  return value[:35]


def suffix_id(base: str, suffix: str) -> str:
  """The base truncated so base + suffix stays Max35Text: the suffix (a per-transaction counter) survives intact."""
  return base[: max(1, 35 - len(suffix))] + suffix


def pain001_transaction_id(message_id: str, index: int) -> str:
  """InstrId / EndToEndId of the credit transfer at `index` (0-based): the message id plus a counter, Max35Text."""
  return suffix_id(max35(message_id), f"-TX{index + 1:04d}")


_NON_DIGIT = re.compile(r"[^0-9]")  # JS \D: ASCII digits only


def generate_pain001(company: Pain001CompanyData, employees: Sequence[dict[str, Any]], options: Pain001Options, *, now: Callable[[], str] = _now_iso) -> str:
  """pain.001.001.03 XML: Document > CstmrCdtTrfInitn > GrpHdr + one PmtInf, a CdtTrfTxInf per employee (who carry
  name, clearingNumber, bankAccountNumber and netSalary)."""
  created = now()
  total = 0.0
  for e in employees:
    total += to_double(e["netSalary"])
  formatted_total = format_decimal(total)
  msg_id = max35(options["messageId"])
  org_digits = _NON_DIGIT.sub("", company["orgNumber"])

  lines: list[str] = []
  lines.append('<?xml version="1.0" encoding="UTF-8"?>')
  lines.append('<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.001.001.03"')
  lines.append('  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">')
  lines.append("  <CstmrCdtTrfInitn>")

  lines.append("    <GrpHdr>")
  lines.append(f"      <MsgId>{escape_xml(msg_id)}</MsgId>")
  lines.append(f"      <CreDtTm>{created}</CreDtTm>")
  lines.append(f"      <NbOfTxs>{len(employees)}</NbOfTxs>")
  lines.append(f"      <CtrlSum>{formatted_total}</CtrlSum>")
  lines.append("      <InitgPty>")
  lines.append(f"        <Nm>{escape_xml(company['name'])}</Nm>")
  if org_digits:
    lines.append("        <Id>")
    lines.append("          <OrgId>")
    lines.append(f"            <Othr><Id>{escape_xml(org_digits)}</Id></Othr>")
    lines.append("          </OrgId>")
    lines.append("        </Id>")
  lines.append("      </InitgPty>")
  lines.append("    </GrpHdr>")

  lines.append("    <PmtInf>")
  lines.append(f"      <PmtInfId>{escape_xml(suffix_id(msg_id, '-PMT'))}</PmtInfId>")
  lines.append("      <PmtMtd>TRF</PmtMtd>")
  lines.append("      <BtchBookg>true</BtchBookg>")
  lines.append(f"      <NbOfTxs>{len(employees)}</NbOfTxs>")
  lines.append(f"      <CtrlSum>{formatted_total}</CtrlSum>")
  lines.append("      <PmtTpInf>")
  lines.append("        <CtgyPurp><Cd>SALA</Cd></CtgyPurp>")
  lines.append("      </PmtTpInf>")
  lines.append(f"      <ReqdExctnDt>{options['paymentDate']}</ReqdExctnDt>")

  lines.append("      <Dbtr>")
  lines.append(f"        <Nm>{escape_xml(company['name'])}</Nm>")
  if org_digits:
    lines.append("        <Id>")
    lines.append("          <OrgId>")
    lines.append(f"            <Othr><Id>{escape_xml(org_digits)}</Id></Othr>")
    lines.append("          </OrgId>")
    lines.append("        </Id>")
  lines.append("      </Dbtr>")
  lines.append("      <DbtrAcct>")
  lines.append("        <Id>")
  lines.append(f"          <IBAN>{escape_xml(company['iban'])}</IBAN>")
  lines.append("        </Id>")
  lines.append("        <Ccy>SEK</Ccy>")
  lines.append("      </DbtrAcct>")
  lines.append("      <DbtrAgt>")
  lines.append("        <FinInstnId>")
  lines.append(f"          <BIC>{escape_xml(company['bic'])}</BIC>")
  lines.append("        </FinInstnId>")
  lines.append("      </DbtrAgt>")

  for i, emp in enumerate(employees):
    tx_id = pain001_transaction_id(msg_id, i)
    parts = payee_account_parts(emp["name"], emp["clearingNumber"], emp["bankAccountNumber"])
    lines.append("      <CdtTrfTxInf>")
    lines.append("        <PmtId>")
    lines.append(f"          <InstrId>{escape_xml(tx_id)}</InstrId>")
    lines.append(f"          <EndToEndId>{escape_xml(tx_id)}</EndToEndId>")
    lines.append("        </PmtId>")
    lines.append("        <Amt>")
    lines.append(f'          <InstdAmt Ccy="SEK">{format_decimal(emp["netSalary"])}</InstdAmt>')
    lines.append("        </Amt>")
    lines.append("        <CdtrAgt>")
    lines.append("          <FinInstnId>")
    lines.append("            <ClrSysMmbId>")
    lines.append("              <ClrSysId><Cd>SESBA</Cd></ClrSysId>")
    lines.append(f"              <MmbId>{parts['clearing4']}</MmbId>")
    lines.append("            </ClrSysMmbId>")
    lines.append("          </FinInstnId>")
    lines.append("        </CdtrAgt>")
    lines.append("        <Cdtr>")
    lines.append(f"          <Nm>{escape_xml(emp['name'])}</Nm>")
    lines.append("        </Cdtr>")
    lines.append("        <CdtrAcct>")
    lines.append("          <Id>")
    lines.append("            <Othr>")
    lines.append(f"              <Id>{parts['account_digits']}</Id>")
    lines.append("              <SchmeNm><Cd>BBAN</Cd></SchmeNm>")
    lines.append("            </Othr>")
    lines.append("          </Id>")
    lines.append("        </CdtrAcct>")
    lines.append("      </CdtTrfTxInf>")

  lines.append("    </PmtInf>")
  lines.append("  </CstmrCdtTrfInitn>")
  lines.append("</Document>")
  return "\n".join(lines)
