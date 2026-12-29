"""The accounts an SIE import needs in the company's chart (port of src/lib/import/account-sync.ts): created with the BAS
metadata when the mapping points at one that is missing, and renamed to the file's own #KONTO names when asked for.

A mapping is api.sie.account_mapper's, with `defaultVatTreatment`, `defaultVatRate` and `vatTreatmentReviewed` after the
mapping step's VAT review."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from itertools import batched
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_classifier import classify_account, js_parse_int
from api.accounts.bas_reference import get_bas_reference
from api.accounts.sru_mapping import compute_sru_code
from api.common.js_error import database_error_fields
from api.common.zod import js_trim
from api.vat.account_vat_treatment import default_rate_for_vat_treatment, is_account_vat_treatment, is_vat_treatment_allowed_for_account_class

# Accounts per INSERT. A full chart is over 1 200 rows with four row triggers each: as one statement it ran for as long as
# the statement timeout allows, so imports failed at random.
INSERT_CHUNK_SIZE: Final = 100

_INSERTED: Final = (
  "user_id",
  "company_id",
  "account_number",
  "account_name",
  "account_class",
  "account_group",
  "account_type",
  "normal_balance",
  "sru_code",
  "k2_excluded",
  "plan_type",
  "is_active",
  "is_system_account",
  "description",
  "sort_order",
  "default_vat_treatment",
  "default_vat_rate",
)


def _account_class(number: str) -> int | None:
  return js_parse_int(number[:1])


def _insert_row(number: str, name: str, company_id: UUID | str, user_id: UUID | str, vat_default: Mapping[str, Any] | None) -> dict[str, Any]:
  """A chart_of_accounts row with what the BAS reference knows of the account, else what its number says (1932 Sparkonto)."""
  reference = get_bas_reference(number)
  known: dict[str, Any]
  if reference is not None:
    known = {
      "account_class": reference["account_class"],
      "account_group": reference["account_group"],
      "account_type": reference["account_type"],
      "normal_balance": reference["normal_balance"],
      "sru_code": reference["sru_code"] if reference["sru_code"] is not None else compute_sru_code(number),
      "k2_excluded": reference["k2_excluded"],
      "description": reference["description"],
    }
  else:
    known = {
      "account_class": _account_class(number),
      "account_group": number[:2],
      **classify_account(number),
      "sru_code": compute_sru_code(number),
      "description": name,
    }
  return {
    "user_id": str(user_id),
    "company_id": str(company_id),
    "account_number": number,
    "account_name": name,
    **known,
    "plan_type": "full_bas",
    "is_active": True,
    "is_system_account": False,
    "sort_order": int(number) if number.isascii() and number.isdigit() else None,
    "default_vat_treatment": vat_default["treatment"] if vat_default else None,
    "default_vat_rate": vat_default["rate"] if vat_default else None,
  }


def build_sie_vat_defaults(mappings: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
  """buildSIEVatDefaults: account number to `{treatment, rate}`, of the reviewed accounts that keep their number (a treatment
  describes the source account, so it does not follow a remap). A treatment without a rate takes the treatment's own.
  Raises ValueError for a treatment that is none, or that the account's class cannot have."""
  defaults: dict[str, dict[str, Any]] = {}
  for mapping in mappings:
    number = mapping.get("targetAccount")
    if not mapping.get("vatTreatmentReviewed") or not number or mapping["sourceAccount"] != number:
      continue
    treatment, rate = mapping.get("defaultVatTreatment"), mapping.get("defaultVatRate")
    if treatment is not None and not is_account_vat_treatment(treatment):
      raise ValueError(f"Invalid VAT treatment for account {number}")
    account_class = _account_class(number)
    if treatment is not None:
      if not is_vat_treatment_allowed_for_account_class(treatment, account_class or 0):
        raise ValueError(f"VAT treatment is not valid for account {number}")
      if rate is None:
        rate = default_rate_for_vat_treatment(treatment, account_class or 0)
    defaults[number] = {"treatment": treatment, "rate": rate}
  return defaults


def build_sie_account_rows(company_id: UUID | str, user_id: UUID | str, mappings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """buildSIEAccountRows: a chart_of_accounts row per distinct target account, named by BAS, else by the last mapping to it.
  The import job stores them as its plan and inserts them under its lease."""
  defaults = build_sie_vat_defaults(mappings)
  by_number = {mapping["targetAccount"]: mapping for mapping in mappings if mapping.get("targetAccount")}

  def name_of(number: str, mapping: Mapping[str, Any]) -> str:
    reference = get_bas_reference(number)
    return (reference["account_name"] if reference else "") or mapping.get("targetName") or mapping.get("sourceName") or f"Konto {number}"

  return [_insert_row(number, name_of(number, mapping), company_id, user_id, defaults.get(number)) for number, mapping in by_number.items()]


async def sync_mapped_accounts(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, mappings: Sequence[Mapping[str, Any]], update_account_names: bool
) -> dict[str, Any]:
  """syncMappedAccounts: make sure every mapped target account is in the chart. Returns `{created, renamed, renamedAccounts,
  renameFailed, error}`; a failure is `error`, never raised, and a rename that fails is only counted.

  The file's name of an account is carried over with `update_account_names`, and only for one that keeps its number: on a
  remap it names the source. A new account is otherwise called what BAS calls it, and an existing one keeps its name. A
  rename touches the name alone, also on a seeded (is_system_account) row, and an equal name is no rename, so importing the
  file again changes nothing."""
  result: dict[str, Any] = {"created": 0, "renamed": 0, "renamedAccounts": [], "renameFailed": 0, "error": None}
  targets = dict.fromkeys(mapping["targetAccount"] for mapping in mappings if mapping.get("targetAccount"))
  if not targets:
    return result

  file_names: dict[str, str] = {}
  fallback_names: dict[str, str] = {}
  for mapping in mappings:
    number = mapping.get("targetAccount")
    if not number:
      continue
    own_name = js_trim(mapping.get("sourceName") or "")
    if update_account_names and own_name and mapping["sourceAccount"] == number:
      file_names[number] = own_name
    if fallback := mapping.get("targetName") or mapping.get("sourceName"):
      fallback_names[number] = fallback

  def name_of(number: str) -> str:
    reference = get_bas_reference(number)
    return file_names.get(number) or (reference["account_name"] if reference else None) or fallback_names.get(number) or f"Konto {number}"

  try:
    vat_defaults = build_sie_vat_defaults(mappings)
    existing = await _account_names(session, company_id, list(targets))
    missing = [number for number in targets if number not in existing]
    rows = [_insert_row(number, name_of(number), company_id, user_id, vat_defaults.get(number)) for number in missing]
    # What a failing statement leaves behind is no harm: the next try reads the chart again.
    for chunk in batched(rows, INSERT_CHUNK_SIZE):
      result["created"] += await _insert_accounts(session, chunk)
    for number, vat_default in vat_defaults.items():
      if number in existing:
        await _update_vat_default(session, company_id, number, vat_default)
  except (SQLAlchemyError, ValueError) as err:
    result["error"] = _message(err)
    return result

  for number, current in existing.items():
    wanted = file_names.get(number)
    if not wanted or wanted == current:
      continue
    try:
      await _rename_account(session, company_id, number, wanted)
    except SQLAlchemyError:
      result["renameFailed"] += 1
      continue
    result["renamed"] += 1
    result["renamedAccounts"].append({"accountNumber": number, "from": current, "to": wanted})
  return result


def _message(err: Exception) -> str:
  fields = database_error_fields(err)
  return fields["message"] if fields else str(err)


# Each statement has a savepoint of its own, so that one the database refuses leaves the import's transaction usable.


async def _account_names(session: AsyncSession, company_id: UUID | str, numbers: Sequence[str]) -> dict[str, str]:
  async with session.begin_nested():
    found = await session.execute(
      text(
        "SELECT account_number, account_name FROM chart_of_accounts WHERE company_id = :company_id AND account_number = ANY(:numbers) ORDER BY account_number"
      ),
      {"company_id": company_id, "numbers": numbers},
    )
    return {row.account_number: row.account_name for row in found}


async def _insert_accounts(session: AsyncSession, rows: Sequence[Mapping[str, Any]]) -> int:
  """How many were inserted: an account that another import made since the chart was read is left as it is."""
  values = ", ".join(f"({', '.join(f':{column}_{at}' for column in _INSERTED)})" for at in range(len(rows)))
  params = {f"{column}_{at}": _bound(column, row.get(column)) for at, row in enumerate(rows) for column in _INSERTED}
  async with session.begin_nested():
    inserted = await session.execute(
      text(
        f"INSERT INTO chart_of_accounts ({', '.join(_INSERTED)}) VALUES {values} ON CONFLICT (company_id, account_number) DO NOTHING RETURNING account_number"
      ),
      params,
    )
    return len(inserted.all())


def _bound(column: str, value: Any) -> Any:
  if column == "k2_excluded":
    return bool(value)
  return Decimal(str(value)) if column == "default_vat_rate" and value is not None else value


async def _update_vat_default(session: AsyncSession, company_id: UUID | str, number: str, vat_default: Mapping[str, Any]) -> None:
  async with session.begin_nested():
    await session.execute(
      text("""
        UPDATE chart_of_accounts SET default_vat_treatment = :treatment, default_vat_rate = :rate
        WHERE company_id = :company_id AND account_number = :number
      """),
      {"company_id": company_id, "number": number, "treatment": vat_default["treatment"], "rate": _bound("default_vat_rate", vat_default["rate"])},
    )


async def _rename_account(session: AsyncSession, company_id: UUID | str, number: str, name: str) -> None:
  async with session.begin_nested():
    await session.execute(
      text("UPDATE chart_of_accounts SET account_name = :name WHERE company_id = :company_id AND account_number = :number"),
      {"company_id": company_id, "number": number, "name": name},
    )
