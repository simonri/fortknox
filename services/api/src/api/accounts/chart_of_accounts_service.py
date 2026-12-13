"""Chart of accounts (kontoplan) writes: create, edit, delete and the bulk activate/deactivate verbs (port of
src/lib/bookkeeping/chart-of-accounts-service.ts, ported early by ledger.api.01). One implementation behind the
dashboard routes (/bookkeeping/accounts/**), the v1 operations and the MCP tools generated from them, so every door
applies the same rules:

- account_class and account_group derive from the number, and the account_type must fit the class
  (account_class_type_conflict), otherwise the account lands on the wrong side of every report;
- a BAS 2026 number prefills name, type, normal balance, description and SRU code (resolve-don't-guess); explicit
  values win, and a number outside the catalogue must name all three core fields;
- a VAT treatment must fit the class, and an omitted booking rate is derived from it; a momsruta override (vat_box)
  only sits on a 26xx VAT account other than 2650;
- a number already in the chart is never created twice: a deactivated one answers ACCOUNT_EXISTS_INACTIVE, so the
  caller reactivates instead;
- an account with journal lines in this company (any status) is never deleted, and a system account never:
  deactivate instead. Its verifikat are immutable under BFL and their lines must keep resolving;
- bulk deactivation skips system accounts, and used accounts unless the caller opts in.

A dry run reads but never writes: it runs every check the real call runs and answers what would happen (it is also
the MCP staging preview).

Inputs are the request's parsed keys (zod_output): a key the caller left out is absent, as `undefined` was in the TS.
"""

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, get_args

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.types import Text

from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, failure, sqlstate
from api.accounts.usage import get_account_usage_counts
from api.money import from_double
from api.vat import service as vat

type ChartAccountType = Literal["asset", "equity", "liability", "revenue", "expense", "untaxed_reserves"]
ACCOUNT_TYPES: tuple[ChartAccountType, ...] = get_args(ChartAccountType.__value__)

# The columns every write answers (ChartAccountRow).
ROW_COLUMNS = ", ".join(
  (
    "id, account_number, account_name, account_class, account_group, account_type, normal_balance, plan_type, is_active",
    "is_system_account, description, default_vat_code, default_vat_rate, default_vat_treatment, vat_box, sru_code, sort_order",
  )
)

# BAS class (first digit) to the account types that may live there, matching the BAS 2026 catalogue. Class 8
# legitimately holds both financial revenue (80xx-83xx) and financial expense (84xx-89xx). Classes 0 and 9 are
# free-use per the BAS standard and stay unconstrained.
_BAS_CLASS_ACCOUNT_TYPES: dict[str, tuple[str, ...]] = {
  "1": ("asset",),
  "2": ("equity", "liability", "untaxed_reserves"),
  "3": ("revenue",),
  "4": ("expense",),
  "5": ("expense",),
  "6": ("expense",),
  "7": ("expense",),
  "8": ("revenue", "expense"),
}


def account_class_type_conflict(account_number: str, account_type: str) -> str | None:
  """An English reason when account_type is illegal for the account's BAS class, else None."""
  # Obeskattade reserver are the 21xx group only: every BAS 2026 account of that type is 21xx (periodiseringsfonder
  # 211x-213x, överavskrivningar 215x, ...). Elsewhere in class 2 the type would move a plain liability or equity row
  # into that section.
  if account_type == "untaxed_reserves" and not account_number.startswith("21"):
    return f"Account {account_number} is outside the 21xx group, the only one that can hold account_type 'untaxed_reserves'."
  first = account_number[:1]
  allowed = _BAS_CLASS_ACCOUNT_TYPES.get(first)
  if not allowed or account_type in allowed:
    return None
  return f"Account {account_number} is in BAS class {first}, which cannot hold account_type '{account_type}' (allowed: {', '.join(allowed)})."


def _class_of(account_number: str) -> float:
  """Number(accountNumber[0]): NaN (here nan) for an empty or non-digit first character."""
  first = account_number[:1]
  return int(first) if first.isdigit() and first.isascii() else float("nan")


def _rate(value: Any) -> Decimal | None:
  """A booking rate as the numeric column takes it: the double's shortest digits (0.12, not 0.1199...), which is what
  PostgREST sent for the JS number."""
  if value is None or isinstance(value, Decimal):
    return value
  return from_double(float(value))


def _vat_rule_failure(account_number: str, treatment: str | None, vat_box: str | None) -> OperationOutcome | None:
  """The VAT rules shared by create and update; None when both pass."""
  account_class = _class_of(account_number)
  if treatment and not vat.is_vat_treatment_allowed_for_account_class(treatment, account_class):
    return failure("ACCOUNT_VAT_TREATMENT_CLASS", details={"account_number": account_number, "default_vat_treatment": treatment})
  if vat_box and not vat.is_vat_box_account(account_number):
    return failure("ACCOUNT_VAT_BOX_NOT_VAT_ACCOUNT", details={"account_number": account_number, "vat_box": vat_box})
  return None


def _exists_failure(account_number: str, is_active: bool | None) -> OperationOutcome:
  if is_active is False:
    return failure(
      "ACCOUNT_EXISTS_INACTIVE",
      details={"account_number": account_number},
      message_sv=f"Kontonummer {account_number} finns redan i din kontoplan men är inaktiverat.",
    )
  return failure("ACCOUNT_EXISTS", details={"account_number": account_number}, message_sv=f"Kontonummer {account_number} finns redan i din kontoplan.")


def _blank(fields: Mapping[str, Any], key: str) -> bool:
  """`v === undefined || (typeof v === 'string' && v.trim() === '')`."""
  if key not in fields:
    return True
  value = fields[key]
  return isinstance(value, str) and _js_trim(value) == ""


# String.prototype.trim's WhiteSpace and LineTerminator set.
_JS_TRIM = "\t\n\v\f\r                  　﻿"


def _js_trim(value: str) -> str:
  return value.strip(_JS_TRIM)


# Upper bounds on the free-text columns, checked here so every door shares them.
_TEXT_LIMITS = {"account_name": 200, "description": 2000, "default_vat_code": 32, "sru_code": 16}


def _utf16_len(value: str) -> int:
  return len(value.encode("utf-16-le")) // 2


def _text_limit_failure(fields: Mapping[str, Any]) -> OperationOutcome | None:
  for field, maximum in _TEXT_LIMITS.items():
    value = fields.get(field)
    if isinstance(value, str) and _utf16_len(value) > maximum:
      return failure(
        "VALIDATION_ERROR",
        details={"field": field, "message": f"{field} can be at most {maximum} characters."},
        message_sv=f"Fältet {field} får vara högst {maximum} tecken.",
      )
  return None


_DIGITS_1_10 = re.compile(r"[0-9]{1,10}")
_FOUR_DIGITS = re.compile(r"[0-9]{4}")


def _existing_number_failure(account_number: str) -> OperationOutcome | None:
  """An existing account's number: digits only. Four for BAS, but a chart imported from another system can carry
  longer sub-accounts ('19301')."""
  if _DIGITS_1_10.fullmatch(account_number):
    return None
  return failure(
    "VALIDATION_ERROR",
    details={"field": "account_number", "message": 'account_number must be digits, e.g. "5410".'},
    message_sv="Kontonummer får bara innehålla siffror.",
  )


async def create_account(ctx: LedgerOperationContext, fields: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create one account. `fields` holds account_number and the optional fields the caller sent (CreateAccountInput)."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  account_number = _js_trim(fields["account_number"])
  if not _FOUR_DIGITS.fullmatch(account_number):
    return failure(
      "VALIDATION_ERROR",
      details={"field": "account_number", "message": "Account number must be exactly 4 digits."},
      message_sv="Kontonummer måste vara 4 siffror.",
    )

  too_long = _text_limit_failure(fields)
  if too_long:
    return too_long

  ref = get_bas_reference(account_number)
  account_name = _js_trim(fields.get("account_name") or "") or (ref["account_name"] if ref else None)
  account_type = fields.get("account_type") if fields.get("account_type") is not None else (ref["account_type"] if ref else None)
  normal_balance = fields.get("normal_balance") if fields.get("normal_balance") is not None else (ref["normal_balance"] if ref else None)
  if not account_name or not account_type or not normal_balance:
    return failure(
      "ACCOUNT_DETAILS_REQUIRED",
      details={"account_number": account_number},
      message_sv=f"Konto {account_number} finns inte i BAS 2026: ange kontonamn, kontotyp och normal balans.",
    )

  conflict = account_class_type_conflict(account_number, account_type)
  if conflict:
    return failure("ACCOUNT_TYPE_CLASS_CONFLICT", details={"account_number": account_number, "account_type": account_type, "reason": conflict})
  vat_failure = _vat_rule_failure(account_number, fields.get("default_vat_treatment"), fields.get("vat_box"))
  if vat_failure:
    return vat_failure

  account_class = int(account_number[0])
  treatment = fields.get("default_vat_treatment")
  default_vat_rate = (
    vat.default_rate_for_vat_treatment(treatment, account_class) if treatment and fields.get("default_vat_rate") is None else fields.get("default_vat_rate")
  )

  description = fields.get("description")
  sru_code = fields.get("sru_code")
  row: dict[str, Any] = {
    "account_number": account_number,
    "account_name": account_name,
    "account_class": account_class,
    "account_group": account_number[:2],
    "account_type": account_type,
    "normal_balance": normal_balance,
    "plan_type": fields["plan_type"] if fields.get("plan_type") is not None else ("full_bas" if ref else "k1"),
    "is_active": True,
    "is_system_account": False,
    # `ref?.description || null`: an empty BAS description stores none.
    "description": ((ref["description"] if ref else None) or None)
    if _blank(fields, "description")
    else (_js_trim(description) if description is not None else None),
    "default_vat_code": _js_trim(fields.get("default_vat_code") or "") or None,
    "default_vat_rate": _rate(default_vat_rate),
    "default_vat_treatment": treatment,
    "vat_box": fields.get("vat_box"),
    "sru_code": (ref["sru_code"] if ref else None) if _blank(fields, "sru_code") else (_js_trim(sru_code) if sru_code is not None else None),
    "sort_order": int(account_number),
  }

  async def lookup_existing() -> Any:
    return await attempt(
      session,
      "SELECT account_number, account_name, is_active FROM chart_of_accounts WHERE company_id = :c AND account_number = :n",
      {"c": company_id, "n": account_number},
    )

  if dry_run:
    existing = await lookup_existing()
    if existing.error is not None:
      log.error("account lookup failed", error=str(existing.error))
      return failure("UNKNOWN_ERROR", error=existing.error)
    if existing.first:
      return _exists_failure(account_number, existing.first["is_active"])
    return OperationOutcome(ok=True, dry_run=True, preview={**row, "source": "bas_2026" if ref else "custom"})

  # The happy path is a single insert: the unique (company_id, account_number) is the arbiter, and only a collision
  # pays for the lookup that tells a live duplicate from a deactivated one.
  inserted = await attempt(
    session,
    f"""
      INSERT INTO chart_of_accounts (
        user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance,
        plan_type, is_active, is_system_account, description, default_vat_code, default_vat_rate, default_vat_treatment,
        vat_box, sru_code, sort_order
      ) VALUES (
        :user_id, :company_id, :account_number, :account_name, :account_class, :account_group, :account_type, :normal_balance,
        :plan_type, true, false, :description, :default_vat_code, :default_vat_rate, :default_vat_treatment,
        :vat_box, :sru_code, :sort_order
      )
      RETURNING {ROW_COLUMNS}
    """,
    {
      "user_id": ctx.user_id,
      "company_id": company_id,
      **{k: v for k, v in row.items() if k not in ("is_active", "is_system_account")},
    },
  )
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      existing = await lookup_existing()
      return _exists_failure(account_number, existing.first["is_active"] if existing.first else None)
    log.error("account create failed", error=str(inserted.error))
    return failure("UNKNOWN_ERROR", error=inserted.error)
  return OperationOutcome(ok=True, data=inserted.first, created=True)


_UPDATABLE_FIELDS = ("account_name", "description", "default_vat_code", "default_vat_rate", "default_vat_treatment", "vat_box", "sru_code", "is_active")
_CLEARABLE_TEXT = frozenset({"description", "default_vat_code", "sru_code"})


async def update_account(ctx: LedgerOperationContext, account_number: str, fields: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Sparse update: only the fields the caller sent reach the row. The number, class, type and normal balance are
  immutable here: an account that should be something else is a new account."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  bad_number = _existing_number_failure(account_number)
  if bad_number:
    return bad_number
  too_long = _text_limit_failure(fields)
  if too_long:
    return too_long

  changes: dict[str, Any] = {}
  for key in _UPDATABLE_FIELDS:
    if key not in fields:
      continue
    value = fields[key]
    if key in _CLEARABLE_TEXT and isinstance(value, str):
      value = None if _js_trim(value) == "" else _js_trim(value)
    if key == "account_name":
      value = _js_trim("null" if value is None else str(value))
      if value == "":
        return failure(
          "VALIDATION_ERROR",
          details={"field": "account_name", "message": "Account name cannot be empty."},
          message_sv="Kontonamn krävs.",
        )
    changes[key] = value

  vat_failure = _vat_rule_failure(account_number, fields.get("default_vat_treatment"), fields.get("vat_box"))
  if vat_failure:
    return vat_failure
  if not changes:
    return failure("ACCOUNT_NOTHING_TO_UPDATE")

  account_class = _class_of(account_number)
  treatment = fields.get("default_vat_treatment")
  needs_stored_rate = bool(treatment) and "default_vat_rate" not in fields

  current: dict[str, Any] | None = None
  if dry_run or needs_stored_rate:
    read = await attempt(
      session,
      """
        SELECT account_number, account_name, description, default_vat_code, default_vat_rate, default_vat_treatment, vat_box, sru_code,
               is_active
        FROM chart_of_accounts WHERE company_id = :c AND account_number = :n
      """,
      {"c": company_id, "n": account_number},
    )
    if read.error is not None:
      log.error("account fetch failed", error=str(read.error))
      return failure("UNKNOWN_ERROR", error=read.error)
    if not read.first:
      return failure("ACCOUNT_NOT_FOUND", details={"account_number": account_number})
    current = read.first

  # A treatment without a rate derives the booking rate only when none is stored, so an existing deliberate rate
  # survives a treatment change. An explicit null rate next to a treatment asks for the derived one.
  if treatment and needs_stored_rate and (current or {}).get("default_vat_rate") is None:
    changes["default_vat_rate"] = vat.default_rate_for_vat_treatment(treatment, account_class)
  elif treatment and "default_vat_rate" in fields and fields["default_vat_rate"] is None:
    changes["default_vat_rate"] = vat.default_rate_for_vat_treatment(treatment, account_class)

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"account_number": account_number, "current": current, "changes": changes})

  if "default_vat_rate" in changes:
    changes["default_vat_rate"] = _rate(changes["default_vat_rate"])
  assignments = ", ".join(f"{key} = :{key}" for key in changes)
  updated = await attempt(
    session,
    f"UPDATE chart_of_accounts SET {assignments} WHERE company_id = :c AND account_number = :n RETURNING {ROW_COLUMNS}",
    {**changes, "c": company_id, "n": account_number},
  )
  if updated.error is not None:
    log.error("account update failed", error=str(updated.error))
    return failure("UNKNOWN_ERROR", error=updated.error)
  # Zero rows (PostgREST's PGRST116 on .single()): the account is not in this company's chart.
  if not updated.first:
    return failure("ACCOUNT_NOT_FOUND", details={"account_number": account_number})
  return OperationOutcome(ok=True, data=updated.first)


async def _usage_counts(ctx: LedgerOperationContext) -> dict[str, int] | OperationOutcome:
  """This company's journal-line count per account (all entry statuses), or the failure."""
  try:
    async with ctx.session.begin_nested():
      rows = await get_account_usage_counts(ctx.session, ctx.company_id)
  except DBAPIError as error:
    ctx.log.error("account usage counts failed", error=str(error))  # noqa: TRY400 (the TS's log.error, no traceback)
    return failure("UNKNOWN_ERROR", error=error)
  return {row["account_number"]: int(row["usage_count"]) or 0 for row in rows}


async def delete_account(ctx: LedgerOperationContext, account_number: str, *, dry_run: bool = False) -> OperationOutcome:
  """Hard-delete an unused, non-system account. There is a small window between the usage check and the delete
  where a concurrent posting could slip in; journal lines reference accounts by number (account_id is ON DELETE SET
  NULL), so the entry itself is never damaged."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  bad_number = _existing_number_failure(account_number)
  if bad_number:
    return bad_number
  read = await attempt(
    session,
    "SELECT id, account_number, account_name, is_system_account FROM chart_of_accounts WHERE company_id = :c AND account_number = :n",
    {"c": company_id, "n": account_number},
  )
  if read.error is not None:
    log.error("account fetch failed", error=str(read.error))
    return failure("UNKNOWN_ERROR", error=read.error)
  account = read.first
  if not account:
    return failure("ACCOUNT_NOT_FOUND", details={"account_number": account_number})
  if account["is_system_account"]:
    return failure("ACCOUNT_SYSTEM_DELETE", details={"account_number": account_number})

  usage = await _usage_counts(ctx)
  if isinstance(usage, OperationOutcome):
    return usage
  usage_count = usage.get(account_number, 0)
  if usage_count > 0:
    return failure("ACCOUNT_IN_USE", details={"account_number": account_number, "usage_count": usage_count})

  # A budget's amounts on the account would go with it (ON DELETE CASCADE): an account a budget uses is not unused
  # (accounted#134).
  budget_lines = await attempt(
    session,
    "SELECT budget_id FROM budget_lines WHERE company_id = :c AND account_number = :n LIMIT 1",
    {"c": company_id, "n": account_number},
  )
  if budget_lines.error is not None:
    log.error("account budget usage failed", error=str(budget_lines.error))
    return failure("UNKNOWN_ERROR", error=budget_lines.error)
  if budget_lines.rows:
    return failure(
      "ACCOUNT_IN_USE",
      message_sv=f"Konto {account_number} har belopp i en budget och kan inte tas bort. Ta bort beloppen ur budgeten först, eller inaktivera kontot.",
      details={"account_number": account_number, "usage_count": 0, "budget_id": str(budget_lines.rows[0]["budget_id"])},
    )

  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"account_number": account_number, "account_name": account["account_name"], "usage_count": 0})

  deleted = await attempt(session, "DELETE FROM chart_of_accounts WHERE id = :id AND company_id = :c", {"id": account["id"], "c": company_id})
  if deleted.error is not None:
    log.error("account delete failed", error=str(deleted.error))
    return failure("UNKNOWN_ERROR", error=deleted.error)
  return OperationOutcome(ok=True, data={"deleted": True, "account_number": account_number})


_NUMBERS = bindparam("numbers", type_=ARRAY(Text()))


def _unique(numbers: list[str]) -> list[str]:
  return list(dict.fromkeys(numbers))


def _bas_insert_row(account_number: str, user_id: Any, company_id: Any) -> dict[str, Any] | None:
  ref = get_bas_reference(account_number)
  if not ref:
    return None
  return {
    "user_id": user_id,
    "company_id": company_id,
    "account_number": ref["account_number"],
    "account_name": ref["account_name"],
    "account_class": ref["account_class"],
    "account_group": ref["account_group"],
    "account_type": ref["account_type"],
    "normal_balance": ref["normal_balance"],
    "plan_type": "full_bas",
    "is_active": True,
    "is_system_account": False,
    "description": ref["description"],
    "sru_code": ref["sru_code"],
    "sort_order": int(ref["account_number"]),
  }


_INSERT_BAS_ROW = """
  INSERT INTO chart_of_accounts (
    user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, plan_type,
    is_active, is_system_account, description, sru_code, sort_order
  ) VALUES (
    :user_id, :company_id, :account_number, :account_name, :account_class, :account_group, :account_type, :normal_balance, :plan_type,
    :is_active, :is_system_account, :description, :sru_code, :sort_order
  )
"""


async def activate_accounts(ctx: LedgerOperationContext, account_numbers: list[str], *, dry_run: bool = False) -> OperationOutcome:
  """Batch-activate accounts: standard BAS 2026 numbers missing from the chart are inserted from the catalogue,
  deactivated rows are reactivated, active ones are skipped. Numbers that are neither in the chart nor in BAS 2026
  are reported in `unknown`, not refused, so activate-and-retry flows can surface them."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  unique_numbers = _unique(account_numbers)

  existing = await attempt(
    session,
    text("SELECT account_number, is_active FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:numbers)").bindparams(_NUMBERS),
    {"c": company_id, "numbers": unique_numbers},
  )
  if existing.error is not None:
    log.error("account activation lookup failed", error=str(existing.error))
    return failure("UNKNOWN_ERROR", error=existing.error)
  active_by_number = {row["account_number"]: row["is_active"] for row in existing.rows}

  to_reactivate: list[str] = []
  to_insert: list[dict[str, Any]] = []
  unknown: list[str] = []
  skipped = 0
  for num in unique_numbers:
    if num in active_by_number:
      if active_by_number[num] is True:
        skipped += 1
      else:
        to_reactivate.append(num)
      continue
    row = _bas_insert_row(num, ctx.user_id, company_id)
    if row:
      to_insert.append(row)
    else:
      unknown.append(num)

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "to_insert": [{"account_number": r["account_number"], "account_name": r["account_name"]} for r in to_insert],
        "to_reactivate": to_reactivate,
        "skipped": skipped,
        "unknown": unknown,
      },
    )

  reactivated: list[dict[str, Any]] = []
  if to_reactivate:
    result = await attempt(
      session,
      text("UPDATE chart_of_accounts SET is_active = true WHERE company_id = :c AND account_number = ANY(:numbers) RETURNING account_number").bindparams(
        _NUMBERS
      ),
      {"c": company_id, "numbers": to_reactivate},
    )
    if result.error is not None:
      log.error("account reactivation failed", error=str(result.error))
      return failure("UNKNOWN_ERROR", error=result.error)
    reactivated = result.rows

  inserted: list[dict[str, Any]] = []
  if to_insert:
    # One bulk insert, as the TS's: a refused row refuses them all.
    result = await attempt(session, _INSERT_BAS_ROW, to_insert)
    if result.error is not None:
      log.error("account activation insert failed", error=str(result.error))
      return failure("UNKNOWN_ERROR", error=result.error)
    inserted = [{"account_number": row["account_number"]} for row in to_insert]

  return OperationOutcome(
    ok=True,
    data={
      "accounts": [*inserted, *reactivated],
      "activated": len(inserted),
      "reactivated": len(reactivated),
      "skipped": skipped,
      "unknown": unknown,
    },
  )


async def deactivate_accounts(ctx: LedgerOperationContext, account_numbers: list[str], include_used: bool, *, dry_run: bool = False) -> OperationOutcome:
  """Batch-deactivate accounts (the post-migration sweep, #2186). System accounts are never deactivated here;
  accounts with postings are skipped unless include_used, because deactivating a used account hides its balances
  from the kontoplan. Already-inactive numbers are counted, numbers not in the chart reported in `unknown`."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log
  unique_numbers = _unique(account_numbers)

  existing = await attempt(
    session,
    text("SELECT account_number, is_active, is_system_account FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:numbers)").bindparams(
      _NUMBERS
    ),
    {"c": company_id, "numbers": unique_numbers},
  )
  if existing.error is not None:
    log.error("account deactivation lookup failed", error=str(existing.error))
    return failure("UNKNOWN_ERROR", error=existing.error)

  usage = await _usage_counts(ctx)
  if isinstance(usage, OperationOutcome):
    return usage

  by_number = {row["account_number"]: row for row in existing.rows}
  to_deactivate: list[str] = []
  skipped_system: list[str] = []
  skipped_used: list[str] = []
  unknown: list[str] = []
  skipped_inactive = 0
  for num in unique_numbers:
    row = by_number.get(num)
    if not row:
      unknown.append(num)
      continue
    if not row["is_active"]:
      skipped_inactive += 1
      continue
    if row["is_system_account"]:
      skipped_system.append(num)
      continue
    # Accounts never posted to are absent from the usage result.
    if num in usage and not include_used:
      skipped_used.append(num)
      continue
    to_deactivate.append(num)

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "to_deactivate": to_deactivate,
        "skipped_system": skipped_system,
        "skipped_used": skipped_used,
        "skipped_inactive": skipped_inactive,
        "unknown": unknown,
      },
    )

  deactivated: list[dict[str, Any]] = []
  if to_deactivate:
    result = await attempt(
      session,
      text("UPDATE chart_of_accounts SET is_active = false WHERE company_id = :c AND account_number = ANY(:numbers) RETURNING account_number").bindparams(
        _NUMBERS
      ),
      {"c": company_id, "numbers": to_deactivate},
    )
    if result.error is not None:
      log.error("account deactivation failed", error=str(result.error))
      return failure("UNKNOWN_ERROR", error=result.error)
    deactivated = result.rows

  return OperationOutcome(
    ok=True,
    data={
      "accounts": deactivated,
      "deactivated": len(deactivated),
      "skipped_system": skipped_system,
      "skipped_used": skipped_used,
      "skipped_inactive": skipped_inactive,
      "unknown": unknown,
    },
  )
