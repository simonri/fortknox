"""pain.001 (ISO 20022) payment file generator for supplier payments (leverantorsbetalningar): port of
src/lib/payments/pain001-supplier.ts, byte for byte (PLAN 4.6).

Dialect: Swedish DOMESTIC giro credit transfers per the Swedish Common Interpretation of ISO 20022 payment messages
(Svenska Bankforeningen, "Common Payment Types in Sweden", Appendix 1), cross-checked against Nordea Corporate Access
Payables pain.001 examples v2.6 (2026-06-22) and validated against Swedbank Validex (eken.validex.net, Swedbank MIG
1.0, run 2026-08-10). Target banks: Swedbank, SEB, Handelsbanken, Nordea (pain.001.001.03 uploaded in the corporate
portal).

Wire-format constraints this file encodes (do not "improve" without a bank implementation guide in hand):

 - No SvcLvl element: SvcLvl SEPA means a SEPA credit transfer (EUR-only); the domestic default (NURG) applies when
   SvcLvl is omitted. No CtgyPurp: SALA/PENS mark salary rails; supplier giro payments are plain transfers.
 - Bankgiro payees are addressed through Bankgirot: CdtrAgt ClrSysMmbId SESBA member 9900, CdtrAcct/Id/Othr with the
   bare BG digits and SchmeNm/Prtry BGNR. Plusgiro payees route SESBA member 9960 with SchmeNm/Cd BBAN. Bank-account
   payees use the clearing number as the SESBA member and the account as BBAN in the form the debtor's bank reads
   (creditor_account: without the clearing for most banks, with it for Danske Bank and Nordea), through the same encoder
   and resolve_domestic_bank_account as the salary file, so the files can never route an account differently.
 - Swedbank MIG (Validex PFH_pain_001_001_03_219): a BGNR creditor demands a BGNR debtor. When the company has a
   bankgiro, bankgiro-payee payments are grouped into their own PmtInf debited from the company bankgiro (DbtrAcct
   Othr/BGNR); other payees are debited from the IBAN.
 - That rule is Swedbank MIG 1.0's, not a property of the payee: which debit account a bankgiro payment takes is decided by
   the DEBTOR'S bank. Danske Bank and Nordea take it from the account only, so there every payee is debited from the IBAN
   (_IBAN_DEBIT_FOR_BANKGIRO_PAYEES below, keyed on the DbtrAgt BIC). Swedbank itself now gets the ISO 2.0 form below. No
   other bank's guide has been applied yet: every other bank keeps this MIG 1.0 form.
 - Creditor postal address ALWAYS (Validex round 3, rule PFH_237 fires on the BGNR path too), and a present PstlAdr
   must carry TwnNm (rule PFH_222): the supplier's town when known, plus Ctry SE (v1 is domestic-only). The debtor
   address rides along the same way from company settings.
 - InitgPty and Dbtr always carry OrgId (Validex PFH_002); the batch service refuses to create a batch for a company
   without an organisationsnummer.
 - A Luhn-valid OCR reference rides RmtInf/Strd with the amount repeated as RfrdDocAmt/RmtdAmt (Validex PFH_217) and
   CdtrRefInf type SCOR, exactly one per transaction. Anything else is an unstructured RmtInf/Ustrd message.
 - Free text is restricted to the MIG character set (Validex PFH_214): Swedish letters survive, other accented
   letters transliterate, anything else becomes '?'. Identifiers and references are ASCII digits by construction.
 - MsgId, PmtInfId, InstrId and EndToEndId are Max35Text.
 - ReqdExctnDt sits on PmtInf, so payments are grouped into one PmtInf per distinct (payment date, debtor account
   form).
 - Determinism: CreDtTm comes from the caller (the batch row's created_at), never from the clock, so re-generating a
   stored batch is byte-identical and bank-side duplicate detection (keyed on MsgId) stays meaningful.

Swedbank ISO 2.0 (debtor `swedbank` set). Swedbank's internet bank validates an uploaded file against its MIG 2.0
(pain.001.001.03 version 2.0.0, 2026-03-09, published as preliminary; Appendix v2.1.0), which refused the form above ("Aktivt
id för fullmaktshavare saknas", crm#1117). A Swedbank debtor with both Swedbank ids gets that guide's form instead:

 - InitgPty/Id/OrgId/Othr/Id is the SignerID and Dbtr/Id/OrgId/Othr/Id the Corporate Pay agreement id, both with
   SchmeNm/Cd BANK; the org number appears nowhere.
 - PmtTpInf SvcLvl NURG + CtgyPurp SUPP: the appendix makes that pair a supplier payment; without CtgyPurp it is an account
   transfer.
 - Every payee is debited from the IBAN: MIG 2.0 takes IBAN or BBAN as the debtor account and has no BGNR form, so MIG 1.0's
   rule 219 is gone.
 - Dbtr/PstlAdr always (Ctry SE, TwnNm when known); DbtrAgt is BIC SWEDSESS, the one value MIG 2.0 allows, plus
   PstlAdr/Ctry SE.
 - Swedbank's 2.0 service pays to bank accounts only today, so the batch and tax-account callers never hand this form a
   bankgiro or plusgiro payee (swedbank_iso2_pays_payee, crm#1156). The alias form below is the one MIG 2.0 describes, kept
   for when Swedbank offers it.
 - Plusgiro payees use SchmeNm/Prtry PGNR. An account whose clearing starts with 8 is MmbId 8CCCC and a 15-digit BBAN.
 - An OCR rides Strd only to a bankgiro or plusgiro payee, and without RfrdDocAmt (MIG 2.0: only with extended remittance;
   RmtdAmt only with CINV; one reference is at most 140 characters). To a bank account an OCR is the Ustrd message: Swedbank
   takes only RF references there.
 - Free text drops the apostrophe, which MIG 2.0's character set lacks.

A Swedbank debtor without the ids (a batch created before 2026-10-11) renders in the MIG 1.0 form, byte for byte, so a stored
file never changes.

Nordea (api.cash_accounts.nordea, crm#1530). InitgPty/Id/OrgId/Othr/Id is the Signer ID with SchmeNm/Cd CUST
(`nordea_signer_id`), which Nordea's upload checks against the file agreement. With the CCM agreement id
(`nordea_agreement_id`) the file takes the form of Nordea's Corporate Access Payables guide and its Sweden examples:

 - Dbtr/Id/OrgId/Othr/Id is the agreement id with SchmeNm/Cd BANK ("mandatory"): Nordea matches the file to the agreement by
   it, and rejected the org number after upload.
 - Dbtr/PstlAdr always, Ctry SE ("Debtor Name, Country and Identification are required"), TwnNm when known.
 - PmtTpInf SvcLvl NURG + CtgyPurp SUPP, as the examples write them.

A Nordea batch made before the agreement id was stored renders as it was first downloaded. Which ids InitgPty and Dbtr carry
is decided for every bank in initiating_party.

Per BFL: the generated file is rakenskapsinformation (underlag) for the payments it initiates. Subject to 7-year
retention.

Arguments are dicts: the debtor `{name, org_number, iban, bic, bankgiro?, city?, swedbank?: {signer_id,
corporate_pay_id}, nordea_signer_id?, nordea_agreement_id?}` (bic also names the bank whose debit account rule applies), each payment `{payee, payee_name,
payee_city?, amount, payment_date, reference}` (payee and reference in api.transactions.payments.supplier_payee's
shapes), and the options `{message_id, created_at}` (created_at an ISO string or an aware datetime).
"""

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any

from api.auth.dates import js_date_parse
from api.cash_accounts.bic import bic_bank_part
from api.cash_accounts.swedbank import SWEDBANK_BIC
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.xml import escape_xml
from api.common.zod import js_trim
from api.transactions.payments.creditor_account import CreditorAccountForm, creditor_account_form, domestic_creditor_account
from api.transactions.payments.initiating_party import debtor_party_id, initiating_party_id
from api.transactions.payments.mig_text import sanitize_mig_text
from api.transactions.payments.pain001_format import format_pain_amount, max35, pain_control_sum, suffix_id
from api.transactions.payments.supplier_payee import GIRO_MESSAGE_MAX

# Debtor banks, by 8-character BIC, that take a payment to a bankgiro number from the bank account (IBAN) only, never from the
# company bankgiro.
#
# DABASESX, Danske Bank: "Danske Bank Message Implementation Guide (CGI-MP), Supported payment types and examples" for
# pain.001.001.03, version 5.3 (2026-08-18). A bankgiro as debtor account (Othr/BGNR) is offered for Swedish salary and Swedish
# account transfer only; all four "Swedish Bankgiro payment" samples and all four "Swedish account transfer with Bankgiro
# Alias" samples debit DbtrAcct/Id/IBAN with DbtrAgt BIC DABASESX. A bankgiro payment debited from the company bankgiro is
# refused there: the debit account is invalid (support ticket 137).
#
# NDEASESS, Nordea: "Corporate Access Payables, Appendix Sweden" (2026-10-08), section 2.3.4, Structure of BBAN account
# numbers at debit level in payments: "Bankgiro number is not to be used as a debtors account." Section 2.3.1 offers IBAN or
# BBAN as the debtor account for Sweden, nothing else.
#
# Every bank not listed keeps the bankgiro debit, except Swedbank in its ISO 2.0 form, which debits the IBAN for every payee
# (see the header). List a bank only with its own implementation guide in hand.
_IBAN_DEBIT_FOR_BANKGIRO_PAYEES = frozenset({"DABASESX", "NDEASESS"})
_NON_DIGIT = js_re(r"\D")


def _iso_day(value: Any) -> str:
  return value if isinstance(value, str) else value.isoformat()


def _cre_dt_tm(created_at: Any) -> str:
  """`new Date(createdAt).toISOString().replace(/\\.\\d{3}Z$/, 'Z')`: UTC, whole seconds (the milliseconds are cut,
  never rounded). An unreadable value throws as toISOString does."""
  if isinstance(created_at, datetime):
    moment = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    ms = math.floor(moment.timestamp() * 1000)
  else:
    parsed = js_date_parse(str(created_at))
    if parsed is None or not math.isfinite(parsed):
      raise ValueError("Invalid time value")
    ms = math.floor(parsed)
  return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_supplier_pain001(debtor: Mapping[str, Any], payments: Sequence[Mapping[str, Any]], options: Mapping[str, Any]) -> str:
  if len(payments) == 0:
    raise ValueError("Betalfilen måste innehålla minst en betalning")

  cre_dt_tm = _cre_dt_tm(options["created_at"])
  msg_id = max35(options["message_id"])
  org_digits = _NON_DIGIT.sub("", debtor["org_number"])
  if not org_digits:
    # Validex PFH_002: InitgPty other/Id must be stated. The batch service guarantees this; a missing org number here
    # is a programming error.
    raise ValueError("Organisationsnummer saknas för betalfilens avsändare")
  # Swedbank's ISO 2.0 form, chosen by the presence of both Swedbank ids.
  swedbank = debtor.get("swedbank") or None
  # Nordea's form, chosen by the presence of the CCM agreement id.
  nordea = swedbank is None and bool(debtor.get("nordea_agreement_id"))
  clean = partial(sanitize_mig_text, apostrophe=swedbank is None)
  # The company bankgiro is a debit account only where the debtor's bank takes one for a bankgiro payment; at Danske Bank and
  # Nordea, and in a Swedbank ISO 2.0 file (MIG 2.0 DbtrAcct: IBAN or BBAN only), it is left out of the file.
  iban_only = swedbank is not None or bic_bank_part(debtor["bic"]) in _IBAN_DEBIT_FOR_BANKGIRO_PAYEES
  debtor_bankgiro = "" if iban_only else _NON_DIGIT.sub("", debtor.get("bankgiro") or "")
  debtor_name = clean(debtor["name"])
  # How a bank-account payee is written: the debtor bank's form, as it reads the file.
  account_form = creditor_account_form(debtor["bic"], swedbank)
  # Sum the per-transaction amounts exactly as they are rendered (rounded to ore): CtrlSum must equal the sum of the
  # InstdAmt values or banks reject the file, and summing raw floats then rounding once can differ by an ore.
  total_amount = _sum_rendered(payments)

  # One PmtInf per distinct (execution date, debtor account form): a BGNR creditor must debit the company bankgiro
  # (Swedbank MIG 1.0 rule 219), everything else debits the IBAN, and ReqdExctnDt is PmtInf-level. Original order is
  # preserved within a group so the file reads like the batch it came from.
  by_group: dict[str, list[Mapping[str, Any]]] = {}
  for payment in payments:
    bgnr_debit = debtor_bankgiro != "" and payment["payee"]["type"] == "bankgiro"
    key = f"{_iso_day(payment['payment_date'])}|{'bgnr' if bgnr_debit else 'acct'}"
    by_group.setdefault(key, []).append(payment)
  group_keys = sorted(by_group, key=lambda k: k.encode("utf-16-be", "surrogatepass"))

  lines: list[str] = []
  lines.append('<?xml version="1.0" encoding="UTF-8"?>')
  lines.append('<Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.001.001.03"')
  lines.append('  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">')
  lines.append("  <CstmrCdtTrfInitn>")

  lines.append("    <GrpHdr>")
  lines.append(f"      <MsgId>{escape_xml(msg_id)}</MsgId>")
  lines.append(f"      <CreDtTm>{cre_dt_tm}</CreDtTm>")
  lines.append(f"      <NbOfTxs>{len(payments)}</NbOfTxs>")
  lines.append(f"      <CtrlSum>{format_pain_amount(total_amount)}</CtrlSum>")
  lines.append("      <InitgPty>")
  lines.append(f"        <Nm>{escape_xml(debtor_name)}</Nm>")
  lines.append("        <Id>")
  lines.append("          <OrgId>")
  # The sender as the debtor's bank knows it (initiating_party): the SignerID at Swedbank (BANK), the Signer ID at Nordea
  # (CUST), the org number elsewhere. An org number there is what both banks refused.
  _push_party_id(lines, initiating_party_id(debtor))
  lines.append("          </OrgId>")
  lines.append("        </Id>")
  lines.append("      </InitgPty>")
  lines.append("    </GrpHdr>")

  tx_counter = 0
  debtor_city = js_trim(debtor.get("city") or "")
  for g, key in enumerate(group_keys):
    date, form = key.split("|")[:2]
    group = by_group[key]
    group_total = _sum_rendered(group)
    bgnr_debit = form == "bgnr"

    lines.append("    <PmtInf>")
    lines.append(f"      <PmtInfId>{escape_xml(suffix_id(msg_id, f'-P{g + 1}'))}</PmtInfId>")
    lines.append("      <PmtMtd>TRF</PmtMtd>")
    lines.append("      <BtchBookg>true</BtchBookg>")
    lines.append(f"      <NbOfTxs>{len(group)}</NbOfTxs>")
    lines.append(f"      <CtrlSum>{format_pain_amount(group_total)}</CtrlSum>")
    if swedbank or nordea:
      # Swedbank's Appendix, Supplier Payments: "requested using the CategoryPurpose code of SUPP (Supplier Payment) and
      # ServiceLevel code NURG"; Nordea's Sweden examples write the same pair. XSD order: PmtTpInf after CtrlSum, SvcLvl
      # before CtgyPurp.
      lines.append("      <PmtTpInf>")
      lines.append("        <SvcLvl><Cd>NURG</Cd></SvcLvl>")
      lines.append("        <CtgyPurp><Cd>SUPP</Cd></CtgyPurp>")
      lines.append("      </PmtTpInf>")
    lines.append(f"      <ReqdExctnDt>{date}</ReqdExctnDt>")
    lines.append("      <Dbtr>")
    lines.append(f"        <Nm>{escape_xml(debtor_name)}</Nm>")
    # XSD order in PostalAddress6: TwnNm before Ctry; PstlAdr before Id. MIG 2.0 marks Dbtr/PstlAdr and its Ctry required, and
    # Nordea's guide the debtor's country, so Swedbank and Nordea always get one.
    if swedbank or nordea or debtor_city:
      lines.append("        <PstlAdr>")
      if debtor_city:
        lines.append(f"          <TwnNm>{escape_xml(clean(debtor_city))}</TwnNm>")
      lines.append("          <Ctry>SE</Ctry>")
      lines.append("        </PstlAdr>")
    lines.append("        <Id>")
    lines.append("          <OrgId>")
    # The debtor as its bank knows it (initiating_party): Swedbank's Corporate Pay agreement id and Nordea's CCM agreement id
    # (both BANK), the org number elsewhere.
    _push_party_id(lines, debtor_party_id(debtor))
    lines.append("          </OrgId>")
    lines.append("        </Id>")
    lines.append("      </Dbtr>")
    lines.append("      <DbtrAcct>")
    lines.append("        <Id>")
    if bgnr_debit:
      lines.append("          <Othr>")
      lines.append(f"            <Id>{escape_xml(debtor_bankgiro)}</Id>")
      lines.append("            <SchmeNm><Prtry>BGNR</Prtry></SchmeNm>")
      lines.append("          </Othr>")
    else:
      lines.append(f"          <IBAN>{escape_xml(debtor['iban'])}</IBAN>")
    lines.append("        </Id>")
    lines.append("        <Ccy>SEK</Ccy>")
    lines.append("      </DbtrAcct>")
    lines.append("      <DbtrAgt>")
    lines.append("        <FinInstnId>")
    if swedbank:
      # MIG 2.0 DbtrAgt BIC: SWEDSESS is the one value allowed (a stored 'swedsessxxx' would not match), and PstlAdr/Ctry is
      # required.
      lines.append(f"          <BIC>{SWEDBANK_BIC}</BIC>")
      lines.append("          <PstlAdr><Ctry>SE</Ctry></PstlAdr>")
    else:
      lines.append(f"          <BIC>{escape_xml(debtor['bic'])}</BIC>")
    lines.append("        </FinInstnId>")
    lines.append("      </DbtrAgt>")

    for payment in group:
      tx_counter += 1
      tx_id = suffix_id(msg_id, f"-TX{tx_counter:04d}")

      lines.append("      <CdtTrfTxInf>")
      lines.append("        <PmtId>")
      lines.append(f"          <InstrId>{escape_xml(tx_id)}</InstrId>")
      lines.append(f"          <EndToEndId>{escape_xml(tx_id)}</EndToEndId>")
      lines.append("        </PmtId>")
      lines.append("        <Amt>")
      lines.append(f'          <InstdAmt Ccy="SEK">{format_pain_amount(payment["amount"])}</InstdAmt>')
      lines.append("        </Amt>")
      _push_creditor(lines, payment, account_form, clean)
      _push_remittance(lines, payment, clean, swedbank_iso2=swedbank is not None)
      lines.append("      </CdtTrfTxInf>")

    lines.append("    </PmtInf>")

  lines.append("  </CstmrCdtTrfInitn>")
  lines.append("</Document>")

  return "\n".join(lines)


def _sum_rendered(payments: Sequence[Mapping[str, Any]]) -> float:
  """Control sums add the amounts AS RENDERED (pain_control_sum)."""
  return pain_control_sum(p["amount"] for p in payments)


def _push_party_id(lines: list[str], party: Mapping[str, Any] | None) -> None:
  """A party's Othr/Id: a bank-assigned id with SchmeNm/Cd, BANK at Swedbank (MIG 2.0), CUST at Nordea, or the org number
  without one. None cannot happen: the generator refused a debtor without an org number."""
  if party is None:
    raise ValueError("Organisationsnummer saknas för betalfilens avsändare")
  if party["scheme"] is None:
    lines.append(f"            <Othr><Id>{escape_xml(party['id'])}</Id></Othr>")
    return
  lines.append("            <Othr>")
  lines.append(f"              <Id>{escape_xml(party['id'])}</Id>")
  lines.append(f"              <SchmeNm><Cd>{party['scheme']}</Cd></SchmeNm>")
  lines.append("            </Othr>")


def _push_creditor(lines: list[str], payment: Mapping[str, Any], account_form: CreditorAccountForm, clean: Callable[[str], str]) -> None:
  """XSD order within CdtTrfTxInf: CdtrAgt before Cdtr before CdtrAcct."""
  payee = payment["payee"]
  match payee["type"]:
    case "bankgiro":
      member_id = "9900"
      account_id = payee["bankgiro"]
      scheme = "<SchmeNm><Prtry>BGNR</Prtry></SchmeNm>"
    case "plusgiro":
      member_id = "9960"
      account_id = payee["plusgiro"]
      # MIG 2.0 Appendix, Payee account identification: an alias payee takes the proprietary code, PGNR for a plusgiro; MIG 1.0
      # wanted Cd BBAN.
      scheme = "<SchmeNm><Prtry>PGNR</Prtry></SchmeNm>" if account_form == "swedbank_iso2" else "<SchmeNm><Cd>BBAN</Cd></SchmeNm>"
    case _:
      # The same encoder as the salary file (creditor_account).
      routing = domestic_creditor_account(payment["payee_name"], payee["clearing"], payee["account"], account_form)
      member_id = routing["member_id"]
      account_id = routing["account_id"]
      scheme = "<SchmeNm><Cd>BBAN</Cd></SchmeNm>"

  lines.append("        <CdtrAgt>")
  lines.append("          <FinInstnId>")
  lines.append("            <ClrSysMmbId>")
  lines.append("              <ClrSysId><Cd>SESBA</Cd></ClrSysId>")
  lines.append(f"              <MmbId>{member_id}</MmbId>")
  lines.append("            </ClrSysMmbId>")
  lines.append("          </FinInstnId>")
  lines.append("        </CdtrAgt>")
  lines.append("        <Cdtr>")
  lines.append(f"          <Nm>{escape_xml(clean(payment['payee_name']))}</Nm>")
  # Always (Validex round 3, rule 237 fires on every path): the supplier's town when known and country SE (v1 scope).
  # XSD order: TwnNm before Ctry.
  lines.append("          <PstlAdr>")
  city = payment.get("payee_city")
  if isinstance(city, str) and js_trim(city):
    lines.append(f"            <TwnNm>{escape_xml(clean(js_trim(city)))}</TwnNm>")
  lines.append("            <Ctry>SE</Ctry>")
  lines.append("          </PstlAdr>")
  lines.append("        </Cdtr>")
  lines.append("        <CdtrAcct>")
  lines.append("          <Id>")
  lines.append("            <Othr>")
  lines.append(f"              <Id>{escape_xml(account_id)}</Id>")
  lines.append(f"              {scheme}")
  lines.append("            </Othr>")
  lines.append("          </Id>")
  lines.append("        </CdtrAcct>")


def _push_remittance(lines: list[str], payment: Mapping[str, Any], clean: Callable[[str], str], *, swedbank_iso2: bool) -> None:
  reference = payment["reference"]
  # MIG 2.0 Appendix: an OCR "can only be used with an Alias creditor account identifier"; a bank account takes RF references
  # only and rejects an incorrect one, so to an account Swedbank gets the OCR as the message.
  structured = reference["type"] == "ocr" and not (swedbank_iso2 and payment["payee"]["type"] == "bank_account")
  lines.append("        <RmtInf>")
  if structured:
    lines.append("          <Strd>")
    if not swedbank_iso2:
      # Validex PFH_217: RfrdDocAmt must be stated when Strd is provided. The remitted amount equals the instructed amount for a
      # full-line payment. Not in Swedbank ISO 2.0: RfrdDocAmt only with extended remittance, RmtdAmt only for CINV, and one
      # reference is at most 140 characters.
      lines.append("            <RfrdDocAmt>")
      lines.append(f'              <RmtdAmt Ccy="SEK">{format_pain_amount(payment["amount"])}</RmtdAmt>')
      lines.append("            </RfrdDocAmt>")
    lines.append("            <CdtrRefInf>")
    lines.append("              <Tp>")
    lines.append("                <CdOrPrtry><Cd>SCOR</Cd></CdOrPrtry>")
    lines.append("              </Tp>")
    lines.append(f"              <Ref>{escape_xml(reference['value'])}</Ref>")
    lines.append("            </CdtrRefInf>")
    lines.append("          </Strd>")
  else:
    lines.append(f"          <Ustrd>{escape_xml(js_slice(clean(reference['value']), GIRO_MESSAGE_MAX))}</Ustrd>")
  lines.append("        </RmtInf>")
