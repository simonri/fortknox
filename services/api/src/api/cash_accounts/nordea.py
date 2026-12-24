"""Nordea's file service for pain.001 (port of src/lib/payments/nordea.ts): the two ids it identifies a file by, defined
once for the supplier, tax-account and salary files and for Settings (crm#1530).

 - The Signer ID, GrpHdr/InitgPty/Id/OrgId/Othr/Id with SchmeNm/Cd CUST: "CUST: Customer identification, i.e. "Signer Id"
   as agreed with (or assigned by) Nordea". Nordea's file upload checks it against the file agreement and refuses any other
   id ("Filen avvisades - fel Signer ID ... Ditt Signer ID är NB...").
 - The CCM agreement id, PmtInf/Dbtr/Id/OrgId/Othr/Id with SchmeNm/Cd BANK: "Customer agreement (Nordea's CCM agreement)
   identification with Nordea is mandatory (BANK)". Nordea matches the file to the Corporate Cash Management agreement, and
   so to the accounts it may debit, by it, and rejects a file without it after upload.

Sources, all on nordea.com: "Corporate Access Payables, Message Implementation Guidelines pain.001.001.03", MIG version 2.4
(2026-06-24), and "pain.001.001.09", MIG version 1.4 (2026-09-16); "Corporate Access Payables, Example per payment type",
version 2.6 (2026-06-22), section 1 and the Sweden examples 5.4 and 5.9, whose Dbtr also carries PstlAdr/Ctry SE and whose
PmtTpInf names SvcLvl NURG; "Service description (for ERP vendors) Corporate Access Lite in Nordea Business", version 1.8
(2026-06-10): a Nordea Business agreement id starts with NB (NB123456), a Corporate Netbank one is digits (1234567890).
"""

from collections.abc import Mapping
from typing import Any

from api.cash_accounts.bic import bic_bank_part
from api.common.zod import js_trim
from api.salary.payment.bank_account import settings_bank_bic

NORDEA_BIC = "NDEASESS"

# JS regex sources, matched with api.common.zod.compile_js_regex.
# The MIG gives "max. 13 digits", but Nordea's own upload names ids of the form NB followed by 11 digits (crm#1530), so
# letters are allowed up to the Max35Text the schema takes. Stored normalised: spaces and hyphens removed, upper case.
NORDEA_SIGNER_ID_PATTERN = r"^[A-Z0-9]{1,35}$"
# The CCM agreement id: NB and digits at Nordea Business, digits at Corporate Netbank, in a Max35Text. Stored normalised
# like the Signer ID.
NORDEA_AGREEMENT_ID_PATTERN = r"^[A-Z0-9]{1,35}$"

# Why a Nordea debtor's pain.001 cannot be made, in Swedish: Nordea refuses a file whose Signer ID is not the one in the
# file agreement.
NORDEA_SIGNER_ID_MISSING_SV = "Nordea kräver företagets Signer ID och avtals-ID i betalfilen. Du får båda av Nordea, och Nordea visar Signer ID när en fil avvisas för fel Signer ID. Fyll i dem under Inställningar → Fakturor."  # noqa: E501

# Why it cannot be made when only the agreement id is missing: Nordea rejects a file it cannot match to the CCM agreement.
NORDEA_AGREEMENT_ID_MISSING_SV = "Nordea kräver företagets avtals-ID (CCM-avtalet) i betalfilen. Du får det av Nordea; i Nordea Business börjar det med NB, till exempel NB123456. Fyll i det under Inställningar → Fakturor."  # noqa: E501


def is_nordea_bic(bic: str | None) -> bool:
  """Whether a BIC names Nordea, read as its bank part."""
  return bic_bank_part(bic) == NORDEA_BIC


def is_nordea_company(settings: Mapping[str, Any]) -> bool:
  """Whether the company's bank resolves to Nordea by the chain the payment files use (settings_bank_bic)."""
  return is_nordea_bic(settings_bank_bic(settings))


def resolve_nordea_file_ids(bic: str | None, settings: Mapping[str, Any] | None) -> dict[str, Any]:
  """The Nordea ids a payment file for this debtor carries: `{"ok": True, "ids": None}` for every other bank, both ids
  (`{"signer_id", "agreement_id"}`) for Nordea, or `{"ok": False, "missing": "nordea_signer_id" | "nordea_agreement_id"}`
  when the debtor is Nordea and either id is missing, because Nordea refuses such a file. A missing Signer ID is named
  first: without it the upload itself fails."""
  if not is_nordea_bic(bic):
    return {"ok": True, "ids": None}
  signer_id = js_trim((settings or {}).get("nordea_signer_id") or "")
  agreement_id = js_trim((settings or {}).get("nordea_agreement_id") or "")
  if not signer_id:
    return {"ok": False, "missing": "nordea_signer_id"}
  if not agreement_id:
    return {"ok": False, "missing": "nordea_agreement_id"}
  return {"ok": True, "ids": {"signer_id": signer_id, "agreement_id": agreement_id}}
