"""The company account a payment file pays from (pain.001 DbtrAcct and DbtrAgt), port of src/lib/payments/paying-account.ts:
one rule for the salary file, the supplier payment batch and the Skatteverket tax file (crm#1483).

Which account. The one the salary verifikat credits the net pay on: for a booked run the bank account on its posted salary entry
(the caller passes it), otherwise the company's primary bank account by resolve_primary_bank_account, the resolution the booking
itself uses, so the books and the file cannot name different accounts. Before this, every file read company_settings.iban, a
mirror of the SEK customer-invoice payee: a company whose invoices printed its savings account paid its salaries from savings
while the verifikat credited 1930.

IBAN. A connected account (bank_connection_id) pays from the IBAN its bank reports (iban), a manual one from the IBAN entered for
it (payee_iban); each falls back to the other. An account with neither borrows company_settings.iban only where that cannot be
another account's IBAN: the account is the company's only enabled SEK bank account, or the company has no bank accounts at all
(the setup from before cash accounts, where the IBAN lived in settings alone). Otherwise the file is refused, naming the account.
A company card (kind 'card') never pays a file and is never counted here.

BIC. The BIC saved on the account, else the one its bank connection names, else looked up from the IBAN's bank code, the
account's clearing number or its bank name (bic_derived: a lookup can be wrong, so the salary file warns about it). An IBAN
borrowed from company_settings brings the BIC saved beside it there first, as it always has; company_settings.bic never pairs
with an account's own IBAN.

Out of scope here: a Bankgirot LB file is sent from company_settings.bankgiro, and Swedbank's SignerID and Corporate Pay id stay
company-level (api.cash_accounts.swedbank). The bank-API payments resolve their own debtor from the account the person picks
(order_debtor), whose BIC pieces this reuses.

PayingAccountSummary, the paying account as a person recognises it: `{"cash_account_id" (None when no cash account row answers),
"name", "ledger_account", "iban_last4"}`. A PayingAccount adds `iban`, `bic` and `bic_derived`.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.service import BookkeepingDatabaseError
from api.bookkeeping.settlement_account import resolve_primary_bank_account
from api.cash_accounts.ledger_slots import normalize_iban
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency
from api.salary.payment.bank_account import lookup_bic_by_bank_name, lookup_bic_by_clearing, normalize_bank_number
from api.transactions.payments.order_debtor import bic_from_swedish_iban, connection_bic

# What a payment file cannot be made without on the paying account.
type PayingAccountMissing = Literal["iban", "bic"]

_WS = js_re(r"\s")

# Banks only: a company card pays no file, and counting one would stop the only bank account borrowing the settings IBAN the day a
# card is added.
_BANK_ACCOUNTS = text("""
  SELECT ca.id::text AS id, ca.name, ca.ledger_account, ca.currency, ca.enabled, ca.iban, ca.payee_iban, ca.bic, ca.clearing_number,
         ca.bank_name, ca.bank_connection_id, bc.bank_name AS connection_bank_name, bc.bic AS connection_bic
  FROM cash_accounts ca
  LEFT JOIN bank_connections bc ON bc.id = ca.bank_connection_id AND bc.company_id = :c
  WHERE ca.company_id = :c AND ca.kind = 'bank'
""")


def _normalize_bic(raw: str | None) -> str | None:
  """A BIC as a file carries it: no whitespace, upper case; None when empty."""
  return _WS.sub("", raw or "").upper() or None


def _own_iban(row: Mapping[str, Any]) -> str | None:
  """The account's own IBAN: the bank's for a connected account, the entered one for a manual account, each falling back to the
  other."""
  reported = normalize_iban(row["iban"])
  entered = normalize_iban(row["payee_iban"])
  return (reported or entered) if row["bank_connection_id"] else (entered or reported)


async def resolve_paying_account(
  session: AsyncSession, company_id: UUID | str, log: Any, *, settings: Mapping[str, Any] | None, booked_ledger_account: str | None = None
) -> dict[str, Any]:
  """`{"ok": True, "account": PayingAccount}` or `{"ok": False, "missing": "iban" | "bic", "account": PayingAccountSummary}`.

  `settings`: the legacy payer columns of company_settings (`iban`, `bic`), borrowed only as the module describes.
  `booked_ledger_account`: the ledger account a booked salary run's verifikat credits the net pay on; None: the primary bank
  account, which is what the booking will credit."""
  settings = settings or {}
  # The TS finds the primary by its row id; ledger_account is unique per company, so a ledger names at most one row.
  ledger_account = booked_ledger_account or await resolve_primary_bank_account(session, company_id, log)

  try:
    rows = (await session.execute(_BANK_ACCOUNTS, {"c": company_id})).mappings().all()
  except DBAPIError as e:
    raise BookkeepingDatabaseError("resolve_paying_account", pg_error_message(e)) from e

  row = next((r for r in rows if r["ledger_account"] == ledger_account), None)

  own = _own_iban(row) if row else None
  enabled_sek = [r for r in rows if r["enabled"] and is_kronor_currency(r["currency"])]
  may_borrow = not rows or (row is not None and len(enabled_sek) == 1 and enabled_sek[0]["id"] == row["id"])
  borrowed = normalize_iban(settings.get("iban")) if not own and may_borrow else None
  iban = own or borrowed

  summary = {
    "cash_account_id": row["id"] if row else None,
    "name": (js_trim(row["name"] or "") if row else "") or None,
    "ledger_account": ledger_account,
    "iban_last4": iban[-4:] if iban else None,
  }
  if not iban:
    return {"ok": False, "missing": "iban", "account": summary}

  settings_bic = _normalize_bic(settings.get("bic")) if borrowed else None
  account: Mapping[str, Any] = row or {}
  named = settings_bic or _normalize_bic(account.get("bic")) or connection_bic({"bic": account.get("connection_bic")})
  bic = (
    named
    or bic_from_swedish_iban(iban)
    or lookup_bic_by_clearing(normalize_bank_number(account.get("clearing_number")))
    or lookup_bic_by_bank_name(account["bank_name"] if account.get("bank_name") is not None else account.get("connection_bank_name"))
  )
  if not bic:
    return {"ok": False, "missing": "bic", "account": summary}
  return {"ok": True, "account": {**summary, "iban": iban, "bic": bic, "bic_derived": named is None}}


def paying_account_label_sv(account: Mapping[str, Any]) -> str:
  """The account as the Swedish file messages name it: "Företagskonto (1930)", or "konto 1930" without a name."""
  return f"{account['name']} ({account['ledger_account']})" if account["name"] else f"konto {account['ledger_account']}"


# Where the paying account's IBAN and BIC are entered, for the Swedish file messages.
PAYING_ACCOUNT_SETTINGS_PATH_SV = "Inställningar → Fakturor, Bankkonton för kundfakturor"


def paying_account_missing_sv(missing: PayingAccountMissing, account: Mapping[str, Any]) -> str:
  """Why no file can be made from the paying account, in Swedish, naming the account and where to fix it. A ledger account no
  bank account answers for (a verifikat on 1930 in a company whose bank accounts sit elsewhere) is fixed by adding the account: a
  new SEK account takes 1930 when it is free."""
  label = paying_account_label_sv(account)
  if missing == "iban" and account["cash_account_id"] is None:
    return (
      f"Betalfilen betalar från {label}, men inget bankkonto med IBAN hör till det. Lägg till bankkontot och dess IBAN under {PAYING_ACCOUNT_SETTINGS_PATH_SV}."
    )
  if missing == "iban":
    return f"Betalfilen betalar från {label}, men kontot saknar IBAN. Fyll i kontots IBAN under {PAYING_ACCOUNT_SETTINGS_PATH_SV}."
  return f"Betalfilen betalar från {label}, men kontots bank (BIC) kunde inte avgöras. Fyll i kontots BIC under {PAYING_ACCOUNT_SETTINGS_PATH_SV}."


def paying_account_missing_en(missing: PayingAccountMissing, account: Mapping[str, Any]) -> str:
  """paying_account_missing_sv in English, for the doors that answer both languages."""
  label = f"{account['name']} ({account['ledger_account']})" if account["name"] else f"account {account['ledger_account']}"
  where = "Settings → Invoices, Bank accounts for customer invoices"
  if missing == "iban" and account["cash_account_id"] is None:
    return f"The payment file pays from {label}, but no bank account with an IBAN belongs to it. Add the bank account and its IBAN under {where}."
  if missing == "iban":
    return f"The payment file pays from {label}, but the account has no IBAN. Fill in its IBAN under {where}."
  return f"The payment file pays from {label}, but the account's bank (BIC) could not be determined. Fill in its BIC under {where}."


def derived_bic_warning_sv(account: Mapping[str, Any]) -> str:
  """The non-blocking note a file carries when its BIC was looked up rather than saved."""
  return (
    f"BIC ({account['bic']}) för {paying_account_label_sv(account)} härleddes från kontots IBAN, clearingnummer eller banknamn. "
    + f"Spara BIC under {PAYING_ACCOUNT_SETTINGS_PATH_SV} om banken avvisar filen."
  )


def paying_account_summary(account: Mapping[str, Any]) -> dict[str, Any]:
  """The account a caller may show: the summary, without the full IBAN."""
  return {key: account[key] for key in ("cash_account_id", "name", "ledger_account", "iban_last4")}
