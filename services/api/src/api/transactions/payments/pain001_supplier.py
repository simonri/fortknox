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
   payees use the clearing number as the SESBA member and the account (without clearing) as BBAN, through the same
   resolveDomesticBankAccount used by the salary generators so the files can never route an account differently.
 - Swedbank MIG (Validex PFH_pain_001_001_03_219): a BGNR creditor demands a BGNR debtor. When the company has a
   bankgiro, bankgiro-payee payments are grouped into their own PmtInf debited from the company bankgiro (DbtrAcct
   Othr/BGNR); other payees are debited from the IBAN.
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

Per BFL: the generated file is rakenskapsinformation (underlag) for the payments it initiates. Subject to 7-year
retention.

Arguments are dicts: the debtor `{name, org_number, iban, bic, bankgiro?, city?}`, each payment `{payee, payee_name,
payee_city?, amount, payment_date, reference}` (payee and reference in api.transactions.payments.supplier_payee's
shapes), and the options `{message_id, created_at}` (created_at an ISO string or an aware datetime).
"""

import math
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from api.auth.dates import js_date_parse
from api.common.js_error import js_slice
from api.common.js_regex import js_re
from api.common.xml import escape_xml
from api.common.zod import js_trim
from api.money import round_ore_double, to_double
from api.salary import service as bank_account
from api.transactions.payments._js import ore_fixed

# The receiver-side giro message field is 25 positions; keep Ustrd within it.
_USTRD_MAX = 25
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
  msg_id = _max35(options["message_id"])
  org_digits = _NON_DIGIT.sub("", debtor["org_number"])
  if not org_digits:
    # Validex PFH_002: InitgPty other/Id must be stated. The batch service guarantees this; a missing org number here
    # is a programming error.
    raise ValueError("Organisationsnummer saknas för betalfilens avsändare")
  debtor_bankgiro = _NON_DIGIT.sub("", debtor.get("bankgiro") or "")
  debtor_name = _sanitize_text(debtor["name"])
  # Sum the per-transaction amounts exactly as they are rendered (rounded to ore): CtrlSum must equal the sum of the
  # InstdAmt values or banks reject the file, and summing raw floats then rounding once can differ by an ore.
  total_amount = _sum_rendered(payments)

  # One PmtInf per distinct (execution date, debtor account form): a BGNR creditor must debit the company bankgiro
  # (Swedbank rule 219), everything else debits the IBAN, and ReqdExctnDt is PmtInf-level. Original order is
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
  lines.append(f"      <CtrlSum>{ore_fixed(total_amount)}</CtrlSum>")
  lines.append("      <InitgPty>")
  lines.append(f"        <Nm>{escape_xml(debtor_name)}</Nm>")
  lines.append("        <Id>")
  lines.append("          <OrgId>")
  lines.append(f"            <Othr><Id>{escape_xml(org_digits)}</Id></Othr>")
  lines.append("          </OrgId>")
  lines.append("        </Id>")
  lines.append("      </InitgPty>")
  lines.append("    </GrpHdr>")

  tx_counter = 0
  debtor_city = debtor.get("city")
  for g, key in enumerate(group_keys):
    date, form = key.split("|")[:2]
    group = by_group[key]
    group_total = _sum_rendered(group)
    bgnr_debit = form == "bgnr"

    lines.append("    <PmtInf>")
    lines.append(f"      <PmtInfId>{escape_xml(_suffix_id(msg_id, f'-P{g + 1}'))}</PmtInfId>")
    lines.append("      <PmtMtd>TRF</PmtMtd>")
    lines.append("      <BtchBookg>true</BtchBookg>")
    lines.append(f"      <NbOfTxs>{len(group)}</NbOfTxs>")
    lines.append(f"      <CtrlSum>{ore_fixed(group_total)}</CtrlSum>")
    lines.append(f"      <ReqdExctnDt>{date}</ReqdExctnDt>")
    lines.append("      <Dbtr>")
    lines.append(f"        <Nm>{escape_xml(debtor_name)}</Nm>")
    # XSD order in PostalAddress6: TwnNm before Ctry; PstlAdr before Id.
    if isinstance(debtor_city, str) and js_trim(debtor_city):
      lines.append("        <PstlAdr>")
      lines.append(f"          <TwnNm>{escape_xml(_sanitize_text(js_trim(debtor_city)))}</TwnNm>")
      lines.append("          <Ctry>SE</Ctry>")
      lines.append("        </PstlAdr>")
    lines.append("        <Id>")
    lines.append("          <OrgId>")
    lines.append(f"            <Othr><Id>{escape_xml(org_digits)}</Id></Othr>")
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
    lines.append(f"          <BIC>{escape_xml(debtor['bic'])}</BIC>")
    lines.append("        </FinInstnId>")
    lines.append("      </DbtrAgt>")

    for payment in group:
      tx_counter += 1
      tx_id = _suffix_id(msg_id, f"-TX{tx_counter:04d}")

      lines.append("      <CdtTrfTxInf>")
      lines.append("        <PmtId>")
      lines.append(f"          <InstrId>{escape_xml(tx_id)}</InstrId>")
      lines.append(f"          <EndToEndId>{escape_xml(tx_id)}</EndToEndId>")
      lines.append("        </PmtId>")
      lines.append("        <Amt>")
      lines.append(f'          <InstdAmt Ccy="SEK">{ore_fixed(payment["amount"])}</InstdAmt>')
      lines.append("        </Amt>")
      _push_creditor(lines, payment)
      _push_remittance(lines, payment["reference"], payment["amount"])
      lines.append("      </CdtTrfTxInf>")

    lines.append("    </PmtInf>")

  lines.append("  </CstmrCdtTrfInitn>")
  lines.append("</Document>")

  return "\n".join(lines)


def _push_creditor(lines: list[str], payment: Mapping[str, Any]) -> None:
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
      scheme = "<SchmeNm><Cd>BBAN</Cd></SchmeNm>"
    case _:
      parts = bank_account.payee_account_parts(payment["payee_name"], payee["clearing"], payee["account"])
      member_id = parts["clearing4"]
      account_id = parts["account_digits"]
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
  lines.append(f"          <Nm>{escape_xml(_sanitize_text(payment['payee_name']))}</Nm>")
  # Always (Validex round 3, rule 237 fires on every path): the supplier's town when known and country SE (v1 scope).
  # XSD order: TwnNm before Ctry.
  lines.append("          <PstlAdr>")
  city = payment.get("payee_city")
  if isinstance(city, str) and js_trim(city):
    lines.append(f"            <TwnNm>{escape_xml(_sanitize_text(js_trim(city)))}</TwnNm>")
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


def _push_remittance(lines: list[str], reference: Mapping[str, str], amount: Any) -> None:
  lines.append("        <RmtInf>")
  if reference["type"] == "ocr":
    lines.append("          <Strd>")
    # Validex PFH_217: RfrdDocAmt must be stated when Strd is provided. The remitted amount equals the instructed
    # amount for a full-line payment.
    lines.append("            <RfrdDocAmt>")
    lines.append(f'              <RmtdAmt Ccy="SEK">{ore_fixed(amount)}</RmtdAmt>')
    lines.append("            </RfrdDocAmt>")
    lines.append("            <CdtrRefInf>")
    lines.append("              <Tp>")
    lines.append("                <CdOrPrtry><Cd>SCOR</Cd></CdOrPrtry>")
    lines.append("              </Tp>")
    lines.append(f"              <Ref>{escape_xml(reference['value'])}</Ref>")
    lines.append("            </CdtrRefInf>")
    lines.append("          </Strd>")
  else:
    lines.append(f"          <Ustrd>{escape_xml(js_slice(_sanitize_text(reference['value']), _USTRD_MAX))}</Ustrd>")
  lines.append("        </RmtInf>")


# ============================================================
# Helpers (deliberately duplicated from the salary generator: that dialect is production-hardened and stays
# untouched; see Accounted's DECISIONS.md 2026-08-10)
# ============================================================


def _sum_rendered(payments: Sequence[Mapping[str, Any]]) -> float:
  """Control sums add the amounts AS RENDERED: each rounded to öre first, summed in doubles."""
  total = 0.0
  for p in payments:
    total += round_ore_double(to_double(p["amount"]))
  return total


# MIG character-set restriction (Validex PFH_pain_001_001_03_214): Swedish letters pass through, other accented Latin
# letters transliterate to their base letter, and anything still outside the allowed set becomes '?', the same
# substitution the Bankgirot LB generator uses. Sanitize BEFORE escape_xml so entity-encoded characters are never
# mangled.
_TRANSLITERATIONS = {
  "é": "e", "è": "e", "ê": "e", "ë": "e", "É": "E", "È": "E", "Ê": "E", "Ë": "E",
  "á": "a", "à": "a", "â": "a", "ã": "a", "Á": "A", "À": "A", "Â": "A", "Ã": "A",
  "í": "i", "ì": "i", "î": "i", "ï": "i", "Í": "I", "Ì": "I", "Î": "I", "Ï": "I",
  "ó": "o", "ò": "o", "ô": "o", "õ": "o", "Ó": "O", "Ò": "O", "Ô": "O", "Õ": "O",
  "ú": "u", "ù": "u", "û": "u", "ü": "u", "Ú": "U", "Ù": "U", "Û": "U", "Ü": "U",
  "ý": "y", "ÿ": "y", "Ý": "Y", "ñ": "n", "Ñ": "N", "ç": "c", "Ç": "C",
  "ø": "o", "Ø": "O", "æ": "a", "Æ": "A", "ß": "ss",
  "š": "s", "Š": "S", "ž": "z", "Ž": "Z", "đ": "d", "Đ": "D",
  # '+' is in the allowed set and reads naturally where Swedish names use '&'.
  "&": "+",
}  # fmt: skip

_ALLOWED_TEXT = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyzåäöÅÄÖ/-?:().,'+ ")


def _sanitize_text(value: str) -> str:
  # NFC first: decomposed input (base letter + combining mark, common in text pasted from PDFs) must fold to the
  # precomposed forms the map knows.
  transliterated = "".join(_TRANSLITERATIONS.get(ch, ch) for ch in unicodedata.normalize("NFC", value))
  # The TS regex has no `u` flag, so it replaces UTF-16 code units: a character outside the BMP becomes '??'.
  return "".join(ch if ch in _ALLOWED_TEXT else ("??" if ord(ch) > 0xFFFF else "?") for ch in transliterated)


def _max35(value: str) -> str:
  return js_slice(value, 35)


def _suffix_id(base: str, suffix: str) -> str:
  return js_slice(base, max(1, 35 - len(suffix))) + suffix
