"""Swedbank's file service for pain.001 (port of src/lib/payments/swedbank.ts): MIG 2.0, "Swedbank pain.001 ISO 2.0", the
service the internet bank validates uploaded files against. Here are the identifiers and account forms it demands that no
other bank's guide in this repo shares, defined once for the supplier, tax-account and salary files and for Settings, so
the gate, the file and the settings row agree on what a Swedbank company is.

Source: Swedbank "Message Implementation Guide pain.001.001.03, Version 2.0.0" (2026-03-09, published as preliminary), its
Appendix v2.1.0 (2026-04-23) and the ISO 2.0 example files (transfer, salary), all on swedbank.se under Betala via fil,
MIG. The older MIG 1.0 service (agreement id 06<orgnr>Bnnn, bankgiro debit) is not produced: one file cannot satisfy both,
and the uploads customers make go to 2.0 (crm#1117). 2.0 pays to bank accounts only (swedbank_iso2_pays_payee, crm#1156).

The file ids are the dict `{"signer_id", "corporate_pay_id"}`: GrpHdr/InitgPty/Id/OrgId/Othr/Id and
PmtInf/Dbtr/Id/OrgId/Othr/Id, both with SchmeNm/Cd BANK.
"""

from collections.abc import Mapping
from typing import Any

from api.cash_accounts.bic import bic_bank_part
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.payment_files.luhn import luhn_check_digit
from api.salary.payment.bank_account import normalize_bank_number, payee_account_parts, settings_bank_bic

# The only DbtrAgt BIC MIG 2.0 allows besides NOTPROVIDED.
SWEDBANK_BIC = "SWEDSESS"

# JS regex sources, matched with api.common.zod.compile_js_regex.
# MIG 2.0: "Swedbank SignerID format : nnnnnnnnnORInnnn (E.g. 123456789ORI0001)".
SWEDBANK_SIGNER_ID_PATTERN = r"^\d{9}ORI\d{4}$"
# MIG 2.0: "Swedbank Corporate Pay ID format: nnnnnnnnnCPOnnnn (E.g. 123456789CPO0001)".
SWEDBANK_CORPORATE_PAY_ID_PATTERN = r"^\d{9}CPO\d{4}$"
# The agreement number of Swedbank's ISO 20022 1.0 file service, which the bank hands a company for "Filöverföring via
# internetbanken": "06", the 10-digit organisationsnummer, then B001 (payments) or R001 (reporting). The files here follow
# 2.0, so both id fields refuse it by name instead of as a wrong format (agent feedback seq 2321961).
SWEDBANK_ISO1_AGREEMENT_PATTERN = r"^06\d{10}[BR]\d{3}$"

_SPACE_OR_HYPHEN = js_re(r"[\s-]")


def is_swedbank_bic(bic: str | None) -> bool:
  """Whether a BIC names Swedbank, read as its bank part."""
  return bic_bank_part(bic) == SWEDBANK_BIC


def is_swedbank_company(settings: Mapping[str, Any]) -> bool:
  """Whether the company's bank resolves to Swedbank by the chain the payment files use (settings_bank_bic). The savings
  banks (clearing 8xxx) resolve to SWEDSESS as well: they run on Swedbank's file service."""
  return is_swedbank_bic(settings_bank_bic(settings))


def normalize_swedbank_id(raw: str) -> str:
  """An id as typed, spaces and hyphens removed, upper case: "123456789-ori-0001" is "123456789ORI0001"."""
  return _SPACE_OR_HYPHEN.sub("", raw).upper()


def resolve_swedbank_file_ids(bic: str | None, settings: Mapping[str, Any] | None) -> dict[str, Any]:
  """The Swedbank ids a payment file for this debtor carries: `{"ok": True, "ids": None}` for every other bank, both ids
  for Swedbank, or `{"ok": False}` when the debtor is Swedbank and either id is missing, because Swedbank refuses such a
  file at upload ("Aktivt id för fullmaktshavare saknas")."""
  if not is_swedbank_bic(bic):
    return {"ok": True, "ids": None}
  signer_id = js_trim((settings or {}).get("swedbank_signer_id") or "")
  corporate_pay_id = js_trim((settings or {}).get("swedbank_corporate_pay_id") or "")
  if not signer_id or not corporate_pay_id:
    return {"ok": False}
  return {"ok": True, "ids": {"signer_id": signer_id, "corporate_pay_id": corporate_pay_id}}


def swedbank_iso2_pays_payee(payee_type: str) -> bool:
  """Whether Swedbank's ISO 2.0 file service pays to a payee of this type: a bank account only, never a bankgiro or
  plusgiro number (crm#1156).

  Swedbank's MIG page lists what each service offers. 2.0: "Överföringar mellan egna konton eller till andra konton" and
  "Löneutbetalningar". 1.0: "Leverantörsbetalningar" and "Bank/Plusgiro betalningar". Swedbank's support, on a supplier
  payment file uploaded under an ISO 2.0 agreement for utbetalningar: payments to bankgiro are not allowed there, "only
  BBAN to BBAN or IBAN to IBAN". The preliminary MIG 2.0 already describes alias payees (BGNR, PGNR) for a later iteration;
  the file generator keeps that form, and this is the one place to open when Swedbank lists them under 2.0."""
  return payee_type == "bank_account"


def swedbank_creditor_account(payee_name: str, clearing_input: str | None, account_input: str | None) -> dict[str, str]:
  """Creditor routing `{"member_id", "account_id"}` for a domestic bank account in a Swedbank ISO 2.0 file (Appendix, Payee
  Account Identification):

   - A 4-digit clearing keeps the separate form, Option 2: CdtrAgt MmbId CCCC, CdtrAcct BBAN the account without the
     clearing.
   - A clearing starting with 8 (Swedbank and the savings banks) "must always be stated" as MmbId 8CCCC and BBAN 8CCCC +
     zero fill + account, always 15 digits. A clearing stored with four digits gets its fifth, the mod 10 check digit of
     the first four, the way the invoice QR derives it.

  Raises PayeeAccountError (naming the payee) for an account no file can carry, exactly as payee_account_parts does."""
  parts = payee_account_parts(payee_name, clearing_input, account_input)
  clearing4, account_digits = parts["clearing4"], parts["account_digits"]
  if not clearing4.startswith("8"):
    return {"member_id": clearing4, "account_id": account_digits}
  clearing = normalize_bank_number(clearing_input)
  # The resolver carries a 5-digit clearing's last digit in front of the account.
  account = account_digits[1:] if len(clearing) == 5 else account_digits
  clearing5 = clearing if len(clearing) == 5 else f"{clearing4}{luhn_check_digit(clearing4)}"
  return {"member_id": clearing5, "account_id": f"{clearing5}{account.rjust(10, '0')}"}
