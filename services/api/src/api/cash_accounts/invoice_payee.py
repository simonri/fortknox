"""Which cash account an invoice prints as payee, and the payee fields on cash accounts (port of
src/lib/cash-accounts/invoice-payee.ts, ported early by banking.api.01).

Accounted's PostgREST calls answered `{ data, error }` and these helpers threw `Error("... failed: <message>")` on
an error; here the driver's error propagates as it is (the route's errorResponse reads its SQLSTATE).
"""

import re
from collections.abc import Mapping
from typing import Any, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.invoices import service as invoices
from api.sie import service as sie

log = structlog.get_logger("cash-accounts/invoice-payee")

PAYEE_FIELDS: tuple[str, ...] = (
  "bank_name",
  "clearing_number",
  "account_number",
  "bankgiro",
  "plusgiro",
  "swish",
  "iban",
  "bic",
  "bank_code",
  "foreign_account_number",
)

_BANK_LEDGER = re.compile(r"^19[2-9]\d$")
# JS `\s` (String.prototype.replace(/\s/g, '')).
_JS_WS = re.compile(r"[\s   -     　﻿]")
# String.prototype.trim's WhiteSpace and LineTerminator set.
_JS_TRIM = "\t\n\v\f\r                  　﻿"


class InvoicePayeeState(TypedDict):
  accounts: list[dict[str, Any]]
  defaults: list[dict[str, Any]]


def cash_account_payee(account: Mapping[str, Any]) -> dict[str, str | None]:
  """The payee fields of a cash account in the shape the invoice renderers read. The printed IBAN is payee_iban,
  never the bank-identity iban column."""
  return invoices.normalize_invoice_payment_account(
    {
      "bank_name": account.get("bank_name"),
      "clearing_number": account.get("clearing_number"),
      "account_number": account.get("account_number"),
      "bankgiro": account.get("bankgiro"),
      "plusgiro": account.get("plusgiro"),
      "swish": account.get("swish"),
      "iban": account.get("payee_iban"),
      "bic": account.get("bic"),
      "bank_code": account.get("bank_code"),
      "foreign_account_number": account.get("foreign_account_number"),
    }
  )


def is_usable_invoice_payee(account: Mapping[str, Any], currency: str) -> bool:
  """Whether the account can be printed on an invoice in `currency`: enabled, flagged as a payee, and carrying the
  identifiers that currency needs (an IBAN for anything but SEK, or the USD/GBP routing triple)."""
  return (
    bool(account.get("enabled")) and bool(account.get("invoice_payee")) and invoices.has_usable_invoice_payment_account(cash_account_payee(account), currency)
  )


def is_bank_cash_account(account: Mapping[str, Any]) -> bool:
  """Bank-type rows only (BAS 1920-1999): never a PSP clearing account (1686, 1680, 1584) or a till (1910-1919)."""
  return _BANK_LEDGER.search(account["ledger_account"]) is not None


def _rows(result: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in result.mappings()]


async def load_invoice_payee_state(session: AsyncSession, company_id: UUID | str) -> InvoicePayeeState:
  """Every bank-type cash account of the company (payee or not) plus the per-currency defaults."""
  accounts = _rows(
    await session.execute(
      text("SELECT * FROM cash_accounts WHERE company_id = :c ORDER BY is_primary DESC, ledger_account ASC"),
      {"c": company_id},
    )
  )
  # PostgREST's unordered read: the table's physical order, here the insertion order.
  defaults = _rows(await session.execute(text("SELECT * FROM invoice_payee_defaults WHERE company_id = :c ORDER BY created_at, id"), {"c": company_id}))
  return {"accounts": [a for a in accounts if is_bank_cash_account(a)], "defaults": defaults}


async def get_default_invoice_payee(session: AsyncSession, company_id: UUID | str, currency: str) -> dict[str, Any] | None:
  """The default payee account for `currency`, or None when none is configured (a failed read logs and is None)."""
  try:
    row = (
      (
        await session.execute(
          text("""
            SELECT ca.* FROM invoice_payee_defaults d
            JOIN cash_accounts ca ON ca.company_id = d.company_id AND ca.id = d.cash_account_id
            WHERE d.company_id = :c AND d.currency = :cur
          """),
          {"c": company_id, "cur": currency},
        )
      )
      .mappings()
      .one_or_none()
    )
  except Exception as e:  # the TS logged and answered null
    log.warning("getDefaultInvoicePayee failed", companyId=str(company_id), currency=currency, error=str(e))
    return None
  return dict(row) if row else None


def _has(update: Mapping[str, Any], key: str) -> bool:
  """`key in update && update[key] !== undefined`: a supplied key (None is an explicit null)."""
  return key in update


def _js_trim(value: str) -> str:
  return value.strip(_JS_TRIM)


def clean(value: str | None) -> str | None:
  if value is None:
    return None
  trimmed = _js_trim(value)
  return trimmed or None


def compact(value: str | None, upper: bool = False) -> str | None:
  """Strip inner whitespace (IBAN, BIC), optionally upper-casing."""
  if value is None:
    return None
  stripped = _JS_WS.sub("", value)
  return stripped.upper() if upper else stripped


async def update_cash_account_payee(
  session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, update: Mapping[str, Any]
) -> dict[str, Any] | None:
  """Update payee fields on one of the company's cash accounts. Only supplied keys are written; explicit None
  clears. The mirror trigger rewrites company_settings from this row when it is a default for some currency."""
  params: dict[str, Any] = {"c": company_id, "id": cash_account_id}
  sets: list[str] = []

  def put(column: str, value: Any) -> None:
    sets.append(f"{column} = :{column}")
    params[column] = value

  for field in ("bank_name", "clearing_number", "account_number", "bankgiro", "plusgiro", "swish"):
    if _has(update, field):
      put(field, clean(update[field]))
  if _has(update, "iban"):
    put("payee_iban", compact(clean(update["iban"]), True))
  if _has(update, "bic"):
    put("bic", compact(clean(update["bic"]), True))
  for field in ("bank_code", "foreign_account_number", "name"):
    if _has(update, field):
      put(field, clean(update[field]))
  if _has(update, "invoice_payee"):
    put("invoice_payee", update["invoice_payee"])

  if not sets:
    row = (await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c AND id = :id"), params)).mappings().one_or_none()
    return dict(row) if row else None
  row = (
    (await session.execute(text(f"UPDATE cash_accounts SET {', '.join(sets)} WHERE company_id = :c AND id = :id RETURNING *"), params)).mappings().one_or_none()
  )
  return dict(row) if row else None


async def set_invoice_payee_default(session: AsyncSession, company_id: UUID | str, currency: str, cash_account_id: UUID | str | None) -> None:
  """Make `cash_account_id` the default payee for `currency`, or clear the default when None. The composite FK
  rejects another company's account and the caller sees the error."""
  if cash_account_id is None:
    await session.execute(text("DELETE FROM invoice_payee_defaults WHERE company_id = :c AND currency = :cur"), {"c": company_id, "cur": currency})
    return
  await session.execute(
    text("""
      INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, :cur, :ca)
      ON CONFLICT (company_id, currency) DO UPDATE SET cash_account_id = EXCLUDED.cash_account_id
    """),
    {"c": company_id, "cur": currency, "ca": cash_account_id},
  )


async def plan_manual_bank_account(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """The read-only half of create_manual_bank_account: which 19xx slot the new account gets, and whether anything
  refuses it: `{ok: True, plan: {ledger_account, currency, iban}}` or `{ok: False, reason: 'ledger_taken' |
  'no_free_ledger' | 'iban_duplicate', ...}`. Refuses an IBAN another of the company's rows already carries, as its
  bank identity (iban) or as its printed payee IBAN (the Grönsinka 1938 case)."""
  from api.cash_accounts.service import find_free_ledger_account

  currency = str(input_["currency"]).upper()
  # find_free_ledger_account treats a slot held by a manual row it may promote as free; this path INSERTS, so every
  # slot any row holds is taken.
  rows = _rows(
    await session.execute(
      text("SELECT id, ledger_account, iban, payee_iban FROM cash_accounts WHERE company_id = :c ORDER BY created_at, id"), {"c": company_id}
    )
  )

  payee = input_.get("payee") or {}
  iban = compact(clean(payee.get("iban")), True)
  if iban:
    for r in rows:
      if compact(clean(r.get("iban")), True) == iban or compact(clean(r.get("payee_iban")), True) == iban:
        return {"ok": False, "reason": "iban_duplicate", "iban": iban, "cash_account_id": str(r["id"])}

  taken = {r["ledger_account"] for r in rows}
  requested_raw = input_.get("ledger_account")
  requested = _js_trim(requested_raw) if isinstance(requested_raw, str) else None
  if requested and requested in taken:
    return {"ok": False, "reason": "ledger_taken", "ledger_account": requested}
  ledger = requested or await find_free_ledger_account(session, company_id, currency, taken)
  if not ledger:
    return {"ok": False, "reason": "no_free_ledger"}
  return {"ok": True, "plan": {"ledger_account": ledger, "currency": currency, "iban": iban}}


async def insert_manual_bank_account(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], plan: Mapping[str, Any]
) -> dict[str, Any]:
  """The writing half: make sure the planned number exists in the chart so bookings and pickers can see it, then
  insert the manual row."""
  ledger = plan["ledger_account"]
  currency = plan["currency"]
  ref = get_bas_reference(ledger)
  chart_name = ref["account_name"] if ref else f"Bankkonto {currency}"
  sync = await sie.sync_mapped_accounts(
    session,
    company_id,
    user_id,
    [
      {
        "sourceAccount": ledger,
        "sourceName": chart_name,
        "targetAccount": ledger,
        "targetName": chart_name,
        "confidence": 1,
        "matchType": "exact",
        "isOverride": False,
      }
    ],
    False,
  )
  if sync.get("error"):
    raise RuntimeError(f"chart sync failed for {ledger}: {sync['error']}")

  payee = input_.get("payee") or {}
  row = (
    (
      await session.execute(
        text("""
          INSERT INTO cash_accounts (
            company_id, ledger_account, currency, name, enabled, is_primary, source, invoice_payee, bank_name, clearing_number,
            account_number, bankgiro, plusgiro, swish, iban, payee_iban, bic, bank_code, foreign_account_number
          ) VALUES (
            :c, :ledger, :currency, :name, true, false, 'manual', :invoice_payee, :bank_name, :clearing_number,
            :account_number, :bankgiro, :plusgiro, :swish, :iban, :iban, :bic, :bank_code, :foreign_account_number
          ) RETURNING *
        """),
        {
          "c": company_id,
          "ledger": ledger,
          "currency": currency,
          "name": _js_trim(input_["name"]),
          "invoice_payee": True if input_.get("invoice_payee") is None else input_["invoice_payee"],
          "bank_name": clean(payee.get("bank_name")),
          "clearing_number": clean(payee.get("clearing_number")),
          "account_number": clean(payee.get("account_number")),
          "bankgiro": clean(payee.get("bankgiro")),
          "plusgiro": clean(payee.get("plusgiro")),
          "swish": clean(payee.get("swish")),
          # A typed account: the printed IBAN is also the account's identity, so a later bank connection with the
          # same IBAN promotes this row in place.
          "iban": plan["iban"],
          "bic": compact(clean(payee.get("bic")), True),
          "bank_code": clean(payee.get("bank_code")),
          "foreign_account_number": clean(payee.get("foreign_account_number")),
        },
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


async def create_manual_bank_account(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """A bank account the user types in (no PSD2 connection). Raises on a refusal; api.cash_accounts.manage answers
  the same refusals as codes."""
  planned = await plan_manual_bank_account(session, company_id, input_)
  if not planned["ok"]:
    if planned["reason"] == "ledger_taken":
      raise RuntimeError(f"Ledger account {planned['ledger_account']} is already a cash account of this company")
    if planned["reason"] == "iban_duplicate":
      raise RuntimeError(f"IBAN {planned['iban']} is already on cash account {planned['cash_account_id']}")
    raise RuntimeError("No free 19xx ledger account for a new bank account")
  return await insert_manual_bank_account(session, company_id, user_id, input_, planned["plan"])


_LEGACY_KEYS = ("bank_name", "clearing_number", "account_number", "bankgiro", "plusgiro", "swish", "iban", "bic")


async def propagate_legacy_payee_write(session: AsyncSession, company_id: UUID | str, changes: Mapping[str, Any]) -> list[str]:
  """Legacy writers (PUT /settings, v1 settings, MCP update_company_settings) still send payment instructions as
  company_settings columns or as the per-currency map. Write them through to the default cash account for each
  currency so the account stays the truth; the mirror trigger then rewrites the map and legacy columns from the
  account. Currencies with no default account are left to the caller's own company_settings write. Returns the
  currencies written through. A key absent from `changes` is the TS's undefined; None is an explicit null."""
  entries: dict[str, Mapping[str, Any]] = {}
  payment_map = changes.get("invoice_payment_accounts")
  if payment_map:
    for currency, account in payment_map.items():
      if not invoices.is_invoice_payment_account_currency(currency) or not account:
        continue
      entries[currency] = account
  if "SEK" not in entries and any(key in changes for key in _LEGACY_KEYS):
    entries["SEK"] = {key: changes[key] for key in _LEGACY_KEYS if key in changes}
  if not entries:
    return []

  defaults = {
    r["currency"]: r["cash_account_id"]
    for r in _rows(await session.execute(text("SELECT currency, cash_account_id FROM invoice_payee_defaults WHERE company_id = :c"), {"c": company_id}))
  }

  written: list[str] = []
  for currency, account in entries.items():
    target = defaults.get(currency)
    adopt = False
    if not target and currency == "SEK":
      # Every company is seeded with a primary SEK account: adopt it as the SEK payee so a first-time bank-details
      # save lands on an account.
      primary = (
        (
          await session.execute(
            text("SELECT id, ledger_account FROM cash_accounts WHERE company_id = :c AND currency = 'SEK' AND enabled AND is_primary"),
            {"c": company_id},
          )
        )
        .mappings()
        .one_or_none()
      )
      if primary and is_bank_cash_account(primary):
        target = primary["id"]
        adopt = True
    if not target:
      continue
    # A full map entry replaces the account's payee (the settings form sends every field); a partial legacy write
    # only touches the supplied keys.
    update: dict[str, Any] = {"invoice_payee": True}
    full = payment_map is not None and currency in payment_map
    for field in PAYEE_FIELDS:
      if full or field in account:
        update[field] = account.get(field)
    # Fields first, default second: the default insert fires the mirror, and it must see the filled account.
    await update_cash_account_payee(session, company_id, target, update)
    if adopt:
      await set_invoice_payee_default(session, company_id, "SEK", target)
    written.append(currency)
  return written
