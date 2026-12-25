"""The paying side of a bank payment: the company's own account and its bank (port of src/lib/payments/orders/debtor.ts).

A payment API addresses the bank by BIC (Open Payments' X-BicFi). The account's bank connection names it first: an Open Payments
connection stores the BIC of the bank the provider read the account from, the very identifier every payment call sends, so a bank
outside the lookup tables (Lunar, for one) pays as its reads do (crm#1314). An Enable Banking connection stores none; then the tables
decide: a Swedish IBAN carries a three-digit bank code right after the check digits, the start of the bank's clearing series, so the
clearing table resolves it, and the bank name of the connection is the fallback for banks outside that table. An account whose bank
cannot be named confidently is refused, never guessed.

An account source is {iban, currency, name, enabled}; a connection source {bank_name, bic?, affiliated_aspsp_id?, psu_type?}, None for
an account with no connection.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.ledger_slots import normalize_iban
from api.common.js_regex import js_re
from api.salary.payment.bank_account import SVEA_BANK_BICS, is_svea_bank_iban, lookup_bic_by_bank_name, lookup_bic_by_clearing
from api.transactions.payments.payment_details import is_valid_iban

type DebtorRefusal = Literal["account_disabled", "not_sek", "iban_missing", "bank_unknown", "bank_not_supported", "not_found"]

_WS = js_re(r"\s")
_BIC = js_re(r"^[A-Z0-9]{8}([A-Z0-9]{3})?$")

_PAYMENT_PROVIDER_UNREACHED_BICS = SVEA_BANK_BICS
"""Banks, by 8-character BIC, that the payment provider does not pay from. Svea Bank (crm#1424): Open Payments hides it from its bank
catalogue, so the bank lookup that comes before every payment answers 404 PRODUCT_UNKNOWN and the person met the refusal only after
approving. An account at such a bank is refused here, so every list says why and no prepare starts."""


def payment_account_context(psu_type: str | None) -> Literal["corporate", "private"]:
  """The account context of a payment call from the connection's psu_type: an enskild firma whose bank agreement is the owner's private
  one connected as 'personal' pays as 'private'; everything else, unknown included, as 'corporate'. Mirrors bank_feed_party's rule, so a
  payment and the reads of the same account tell the bank the same thing."""
  return "private" if psu_type == "personal" else "corporate"


def bic_from_swedish_iban(iban: str) -> str | None:
  """BIC for a Swedish IBAN from its bank code, or None when the code is not confidently known."""
  normalized = normalize_iban(iban)
  if normalized is None or not normalized.startswith("SE") or len(normalized) != 24:
    return None
  return lookup_bic_by_clearing(f"{normalized[4:7]}0")


def connection_bic(connection: Mapping[str, Any] | None) -> str | None:
  """The connection's own BIC in the form a payment call carries (8 or 11 characters), or None when it stores none."""
  bic = _WS.sub("", (connection or {}).get("bic") or "").upper()
  return bic if _BIC.search(bic) else None


def debtor_connection(row: Mapping[str, Any]) -> dict[str, Any] | None:
  """The connection source of an account row read with its connection's columns beside it (connection_bank_name, connection_bic,
  affiliated_aspsp_id, psu_type)."""
  if not row["bank_connection_id"]:
    return None
  return {
    "bank_name": row["connection_bank_name"],
    "bic": row["connection_bic"],
    "affiliated_aspsp_id": row["affiliated_aspsp_id"],
    "psu_type": row["psu_type"],
  }


def _refused(reason: DebtorRefusal) -> dict[str, Any]:
  return {"ok": False, "reason": reason}


def resolve_debtor(account: Mapping[str, Any], connection: Mapping[str, Any] | None) -> dict[str, Any]:
  """resolveDebtor: `{ok: True, debtor}`, the snapshot an order carries ({iban, bban, bic, name, currency, bank_name,
  affiliated_aspsp_id, psu_type}), or `{ok: False, reason}`."""
  if not account["enabled"]:
    return _refused("account_disabled")
  if (account["currency"] or "").upper() != "SEK":
    return _refused("not_sek")
  iban = normalize_iban(account["iban"])
  if iban is None or not is_valid_iban(iban):
    return _refused("iban_missing")
  source = connection or {}
  bank_name = source.get("bank_name")
  bic = connection_bic(connection) or bic_from_swedish_iban(iban) or lookup_bic_by_bank_name(bank_name)
  if not bic:
    # A Svea account with no BIC to go by is still Svea (crm#2071): named, not unknown.
    return _refused("bank_not_supported" if is_svea_bank_iban(iban) else "bank_unknown")
  if bic[:8] in _PAYMENT_PROVIDER_UNREACHED_BICS:
    return _refused("bank_not_supported")
  return {
    "ok": True,
    "debtor": {
      "iban": iban,
      "bban": None,
      "bic": bic,
      "name": account["name"],
      "currency": "SEK",
      "bank_name": bank_name,
      # Enable Banking connections store no affiliate: None, nothing is derived.
      "affiliated_aspsp_id": source.get("affiliated_aspsp_id"),
      "psu_type": source.get("psu_type"),
    },
  }


async def load_debtor(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> dict[str, Any]:
  """loadDebtor: the company's account a payment leaves from, as the debtor snapshot an order carries: the cash account and the bank
  connection behind it, through resolve_debtor. 'not_found' for an account the company does not have (or a read that failed, as the TS
  dropped its error). Every prepare reads it here, so they pay from an account by one rule."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("""
              SELECT ca.iban, ca.currency, ca.name, ca.enabled, ca.bank_connection_id, bc.bank_name AS connection_bank_name,
                     bc.bic AS connection_bic, bc.affiliated_aspsp_id, bc.psu_type
                FROM cash_accounts ca
                LEFT JOIN bank_connections bc ON bc.id = ca.bank_connection_id AND bc.company_id = ca.company_id
               WHERE ca.id = :id AND ca.company_id = :c
            """),
            {"id": cash_account_id, "c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    row = None
  return resolve_debtor(row, debtor_connection(row)) if row is not None else _refused("not_found")
