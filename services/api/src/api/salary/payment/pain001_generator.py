"""pain.001.001.03 (ISO 20022) for a Swedish domestic salary batch (port of
src/lib/salary/payment/pain001-generator.ts). Byte-for-byte the TS's output, pinned by
tests/parity/salary/pain001.expected.json.gz.

Dialect: Swedish DOMESTIC salary credit transfers per the Swedish Common Interpretation of ISO 20022 (Svenska
Bankföreningen, Appendix 1, Example 4: Salaries), cross-checked against Nordea's pain.001 examples v2.6. Target banks:
SEB, Handelsbanken, Nordea and every bank without its own guide here. Wire-format constraints (do not "improve" without
a bank implementation guide in hand):

 - Salary batches are marked only with CtgyPurp SALA. SvcLvl SEPA is EUR-only; the domestic default (NURG) applies when
   SvcLvl is omitted.
 - No remittance information: the employee's statement text comes from the Dataclearing LÖN code derived from SALA.
 - The employee account is addressed domestically: the clearing in CdtrAgt under SESBA, and CdtrAcct/Othr with SchmeNm
   BBAN in the form the company's bank reads (api.transactions.payments.creditor_account): without the clearing for most
   banks, with it for Danske Bank and Nordea.
 - MsgId, PmtInfId, InstrId and EndToEndId are Max35Text: bases are truncated so suffixes always fit.

Swedbank (debtor BIC SWEDSESS, the savings banks included) validates an upload against its own guide, MIG 2.0, and
refuses the form above (crm#1117). With the company's Swedbank ids the file follows MIG 2.0: InitgPty the SignerID and
Dbtr the Corporate Pay agreement id (SchmeNm BANK), SvcLvl NURG before CtgyPurp SALA, ReqdExctnDt the banking day before
payday (Swedbank's debit day; the run keeps payday as its payment date), PstlAdr on Dbtr and Cdtr, DbtrAgt SWEDSESS with
country SE, a clearing starting with 8 as MmbId 8CCCC with a 15-digit BBAN, and names without apostrophes.

Nordea (crm#1530): InitgPty carries the Signer ID with SchmeNm CUST. With the CCM agreement id Dbtr carries it with
SchmeNm BANK plus PstlAdr with country SE, and PmtTpInf SvcLvl NURG; the rest keeps the common form. Which ids InitgPty
and Dbtr carry is decided for every bank in api.transactions.payments.initiating_party.

Per BFL the file is räkenskapsinformation (underlag) linked to the salary journal entry, subject to 7-year retention.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NotRequired, TypedDict

from api.cash_accounts.swedbank import SWEDBANK_BIC
from api.common.xml import escape_xml
from api.common.zod import js_trim
from api.transactions.payments.bank_days import previous_bank_day_iso
from api.transactions.payments.creditor_account import creditor_account_form, domestic_creditor_account
from api.transactions.payments.initiating_party import debtor_party_id, initiating_party_id
from api.transactions.payments.mig_text import sanitize_mig_text
from api.transactions.payments.pain001_format import format_pain_amount, max35, pain_control_sum, suffix_id


class Pain001CompanyData(TypedDict):
  """`city` is the Dbtr town of Swedbank's and Nordea's forms. The bank-assigned ids are resolve_bank_file_ids's: set
  only for a debtor at that bank, and the file then takes its form."""

  name: str
  orgNumber: str
  iban: str
  bic: str
  city: NotRequired[str | None]
  swedbank: NotRequired[Mapping[str, str] | None]
  nordea_signer_id: NotRequired[str | None]
  nordea_agreement_id: NotRequired[str | None]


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


def pain001_transaction_id(message_id: str, index: int) -> str:
  """InstrId / EndToEndId of the credit transfer at `index` (0-based): the message id plus a counter, Max35Text."""
  return suffix_id(max35(message_id), f"-TX{index + 1:04d}")


def _party_id(indent: str, party: Mapping[str, Any] | None) -> list[str]:
  """Id/OrgId/Othr of a party: a bank-assigned id with its SchmeNm/Cd, the org number without, nothing when there is
  neither."""
  if party is None:
    return []
  scheme = f"<SchmeNm><Cd>{party['scheme']}</Cd></SchmeNm>" if party["scheme"] else ""
  return [
    f"{indent}<Id>",
    f"{indent}  <OrgId>",
    f"{indent}    <Othr><Id>{escape_xml(party['id'])}</Id>{scheme}</Othr>",
    f"{indent}  </OrgId>",
    f"{indent}</Id>",
  ]


def _postal_address(indent: str, town: str | None, text: Callable[[str], str]) -> list[str]:
  """PstlAdr with the town when known and country SE (XSD order: TwnNm before Ctry)."""
  trimmed = js_trim(town or "")
  return [
    f"{indent}<PstlAdr>",
    *([f"{indent}  <TwnNm>{text(trimmed)}</TwnNm>"] if trimmed else []),
    f"{indent}  <Ctry>SE</Ctry>",
    f"{indent}</PstlAdr>",
  ]


def generate_pain001(company: Pain001CompanyData, employees: Sequence[dict[str, Any]], options: Pain001Options, *, now: Callable[[], str] = _now_iso) -> str:
  """pain.001.001.03 XML: Document > CstmrCdtTrfInitn > GrpHdr + one PmtInf, a CdtTrfTxInf per employee (who carry
  name, clearingNumber, bankAccountNumber, netSalary and, for Swedbank's form, city)."""
  created = now()
  # The amounts as rendered, so CtrlSum equals the sum of the InstdAmt values.
  formatted_total = format_pain_amount(pain_control_sum(e["netSalary"] for e in employees))
  msg_id = max35(options["messageId"])
  swedbank = company.get("swedbank")
  # Nordea's form, chosen by the presence of the CCM agreement id.
  nordea = not swedbank and bool(company.get("nordea_agreement_id"))
  debtor = {**company, "org_number": company["orgNumber"]}

  def text(value: str) -> str:
    """Free text: as given for the other banks, the MIG 2.0 character set for Swedbank."""
    return escape_xml(sanitize_mig_text(value, apostrophe=False) if swedbank else value)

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
  lines.append(f"        <Nm>{text(company['name'])}</Nm>")
  lines.extend(_party_id("        ", initiating_party_id(debtor)))
  lines.append("      </InitgPty>")
  lines.append("    </GrpHdr>")

  lines.append("    <PmtInf>")
  lines.append(f"      <PmtInfId>{escape_xml(suffix_id(msg_id, '-PMT'))}</PmtInfId>")
  lines.append("      <PmtMtd>TRF</PmtMtd>")
  lines.append("      <BtchBookg>true</BtchBookg>")
  lines.append(f"      <NbOfTxs>{len(employees)}</NbOfTxs>")
  lines.append(f"      <CtrlSum>{formatted_total}</CtrlSum>")
  lines.append("      <PmtTpInf>")
  # XSD order: SvcLvl before CtgyPurp. Swedbank requires NURG and Nordea's example writes it; the others default to it.
  if swedbank or nordea:
    lines.append("        <SvcLvl><Cd>NURG</Cd></SvcLvl>")
  lines.append("        <CtgyPurp><Cd>SALA</Cd></CtgyPurp>")
  lines.append("      </PmtTpInf>")
  # Swedbank's requested date is its debit day: the banking day before payday.
  execution_date = previous_bank_day_iso(options["paymentDate"]) if swedbank else options["paymentDate"]
  lines.append(f"      <ReqdExctnDt>{execution_date}</ReqdExctnDt>")

  lines.append("      <Dbtr>")
  lines.append(f"        <Nm>{text(company['name'])}</Nm>")
  # XSD order: PstlAdr before Id. Swedbank's MIG 2.0 and Nordea's guide require the debtor's country.
  if swedbank or nordea:
    lines.extend(_postal_address("        ", company.get("city"), text))
  lines.extend(_party_id("        ", debtor_party_id(debtor)))
  lines.append("      </Dbtr>")
  lines.append("      <DbtrAcct>")
  lines.append("        <Id>")
  lines.append(f"          <IBAN>{escape_xml(company['iban'])}</IBAN>")
  lines.append("        </Id>")
  lines.append("        <Ccy>SEK</Ccy>")
  lines.append("      </DbtrAcct>")
  lines.append("      <DbtrAgt>")
  lines.append("        <FinInstnId>")
  if swedbank:
    # MIG 2.0 allows SWEDSESS (or NOTPROVIDED) only, never a BIC11 variant.
    lines.append(f"          <BIC>{SWEDBANK_BIC}</BIC>")
    lines.append("          <PstlAdr><Ctry>SE</Ctry></PstlAdr>")
  else:
    lines.append(f"          <BIC>{escape_xml(company['bic'])}</BIC>")
  lines.append("        </FinInstnId>")
  lines.append("      </DbtrAgt>")

  # The account form is the debtor bank's: it is the bank that reads the file.
  account_form = creditor_account_form(company["bic"], swedbank)
  for i, emp in enumerate(employees):
    tx_id = pain001_transaction_id(msg_id, i)
    account = domestic_creditor_account(emp["name"], emp["clearingNumber"], emp["bankAccountNumber"], account_form)
    lines.append("      <CdtTrfTxInf>")
    lines.append("        <PmtId>")
    lines.append(f"          <InstrId>{escape_xml(tx_id)}</InstrId>")
    lines.append(f"          <EndToEndId>{escape_xml(tx_id)}</EndToEndId>")
    lines.append("        </PmtId>")
    lines.append("        <Amt>")
    lines.append(f'          <InstdAmt Ccy="SEK">{format_pain_amount(emp["netSalary"])}</InstdAmt>')
    lines.append("        </Amt>")
    lines.append("        <CdtrAgt>")
    lines.append("          <FinInstnId>")
    lines.append("            <ClrSysMmbId>")
    lines.append("              <ClrSysId><Cd>SESBA</Cd></ClrSysId>")
    lines.append(f"              <MmbId>{account['member_id']}</MmbId>")
    lines.append("            </ClrSysMmbId>")
    lines.append("          </FinInstnId>")
    lines.append("        </CdtrAgt>")
    lines.append("        <Cdtr>")
    lines.append(f"          <Nm>{text(emp['name'])}</Nm>")
    if swedbank:
      lines.extend(_postal_address("          ", emp.get("city"), text))
    lines.append("        </Cdtr>")
    lines.append("        <CdtrAcct>")
    lines.append("          <Id>")
    lines.append("            <Othr>")
    lines.append(f"              <Id>{account['account_id']}</Id>")
    lines.append("              <SchmeNm><Cd>BBAN</Cd></SchmeNm>")
    lines.append("            </Othr>")
    lines.append("          </Id>")
    lines.append("        </CdtrAcct>")
    lines.append("      </CdtTrfTxInf>")

  lines.append("    </PmtInf>")
  lines.append("  </CstmrCdtTrfInitn>")
  lines.append("</Document>")
  return "\n".join(lines)
