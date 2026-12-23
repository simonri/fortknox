"""The bank-assigned ids a pain.001 file names its parties by, and which of them a company must store before a file can be
made (port of src/lib/payments/initiating-party.ts): the one place that decides, per debtor bank, both the sender
(GrpHdr/InitgPty/Id/OrgId/Othr) and the debtor (PmtInf/Dbtr/Id/OrgId/Othr), for the supplier, tax-account and salary files
alike, so the generators cannot drift apart.

A bank's file service checks these ids against the file agreement and refuses a file whose ids it does not know, so the
organisationsnummer is written only where no guide in this repo says otherwise:

 - Swedbank (SWEDSESS, savings banks included): InitgPty the SignerID and Dbtr the Corporate Pay agreement id, both
   SchmeNm/Cd BANK (api.cash_accounts.swedbank, crm#1117).
 - Nordea (NDEASESS): InitgPty the Signer ID with SchmeNm/Cd CUST and Dbtr the CCM agreement id with SchmeNm/Cd BANK
   (api.cash_accounts.nordea, crm#1530).
 - Every other bank: the organisationsnummer in both, with no scheme.

A bank found to assign its own id gets its module, a line in each function here and a Settings field; every file follows.

BankFileIds is the dict `{"swedbank": {"signer_id", "corporate_pay_id"} | None, "nordea_signer_id", "nordea_agreement_id"}`;
a debtor passed to the party functions is the same keys (each optional) beside `org_number`. A party id is `{"id",
"scheme"}`, scheme 'BANK', 'CUST' or None for the org number, which goes without.
"""

from collections.abc import Mapping
from typing import Any

from api.cash_accounts.nordea import resolve_nordea_file_ids
from api.cash_accounts.swedbank import resolve_swedbank_file_ids
from api.common.js_regex import js_re
from api.common.zod import js_trim

_NON_DIGIT = js_re(r"\D")


def _empty_fields(settings: Mapping[str, Any] | None, fields: tuple[str, ...]) -> list[str]:
  return [field for field in fields if not js_trim((settings or {}).get(field) or "")]


def resolve_bank_file_ids(bic: str | None, settings: Mapping[str, Any] | None) -> dict[str, Any]:
  """The bank-assigned ids a file for a debtor at this BIC carries, read from company settings: `{"ok": True, "ids":
  BankFileIds}`, or `{"ok": False, "missing": "swedbank_ids" | "nordea_signer_id" | "nordea_agreement_id", "fields"}`, the
  bank's name for the refusal and the empty company_settings columns."""
  swedbank = resolve_swedbank_file_ids(bic, settings)
  if not swedbank["ok"]:
    return {"ok": False, "missing": "swedbank_ids", "fields": _empty_fields(settings, ("swedbank_signer_id", "swedbank_corporate_pay_id"))}
  nordea = resolve_nordea_file_ids(bic, settings)
  if not nordea["ok"]:
    return {"ok": False, "missing": nordea["missing"], "fields": _empty_fields(settings, ("nordea_signer_id", "nordea_agreement_id"))}
  ids = nordea["ids"] or {}
  return {
    "ok": True,
    "ids": {"swedbank": swedbank["ids"], "nordea_signer_id": ids.get("signer_id"), "nordea_agreement_id": ids.get("agreement_id")},
  }


def _org_number_id(org_number: str) -> dict[str, Any] | None:
  """The org number as a party id, or None when there is none."""
  org_digits = _NON_DIGIT.sub("", org_number)
  return {"id": org_digits, "scheme": None} if org_digits else None


def initiating_party_id(debtor: Mapping[str, Any]) -> dict[str, Any] | None:
  """The InitgPty id of a file for this debtor, or None when it has none: no bank-assigned id and no org number."""
  if debtor.get("swedbank"):
    return {"id": debtor["swedbank"]["signer_id"], "scheme": "BANK"}
  if debtor.get("nordea_signer_id"):
    return {"id": debtor["nordea_signer_id"], "scheme": "CUST"}
  return _org_number_id(debtor["org_number"])


def debtor_party_id(debtor: Mapping[str, Any]) -> dict[str, Any] | None:
  """The Dbtr id of a file for this debtor, or None when it has none: the agreement id the debtor's bank assigned, else the
  org number. A Nordea batch made before the agreement id was stored has none, and its file regenerates with the org number
  as it was first downloaded."""
  if debtor.get("swedbank"):
    return {"id": debtor["swedbank"]["corporate_pay_id"], "scheme": "BANK"}
  if debtor.get("nordea_agreement_id"):
    return {"id": debtor["nordea_agreement_id"], "scheme": "BANK"}
  return _org_number_id(debtor["org_number"])
