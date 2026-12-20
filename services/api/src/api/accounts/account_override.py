"""An explicit account override on a category-derived MappingResult (port of src/lib/bookkeeping/account-override.ts).

Same semantics as the v1 REST categorize route: the override replaces the business side of the mapping (debit when
money goes out, credit when money comes in) AFTER the settlement account has been applied, so callers can book on
company-custom accounts (e.g. VMB accounts) that the fixed category maps cannot reach.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_classifier import js_parse_int
from api.accounts.ops import db_message
from api.bookkeeping import service as bookkeeping


class UnusableOverrideError(Exception):
  """An override account the chart cannot take (missing or inactive), coded TX_CATEGORIZE_INVALID_ACCOUNT as the v1
  categorize route answers for the same argument; uncoded, an MCP agent got UNKNOWN_ERROR and retry advice. The text
  stays Swedish: the approval commit shows it to the user as is."""

  js_name = "Error"
  code = "TX_CATEGORIZE_INVALID_ACCOUNT"


class SameAccountOverrideError(Exception):
  """An override that would debit and credit the same account, coded TX_CATEGORIZE_INVALID_MAPPING."""

  js_name = "Error"
  code = "TX_CATEGORIZE_INVALID_MAPPING"


def reconcile_rc_basis_with_cost_account(mapping_result: dict[str, Any], transaction_amount: Any, account: str, account_vat_treatment: Any) -> dict[str, Any]:
  """Reconcile a reverse-charge purchase's basis pair with the account its cost line was moved to. The category path
  adds the 45xx/4598 pair for its own default cost account; when an override puts the cost line on an account that
  reports ruta 20-24 by itself, the pair would count the purchase twice. The fiktiv moms (2645/2614) stays either
  way. Only the money-out side can carry a reverse-charge purchase, so an income override is left alone.

  Removed from account-override.ts at f55bc8614, where every caller settles the pair with reconcileRcBasisWithChart
  (rc-basis-reconcile.ts, bookkeeping.api.15). Kept until that lands: the banking callers still at the old pin call
  it after the override, and the template doors with UNDEFINED, since they do not read the account's row."""
  if transaction_amount >= 0:
    return mapping_result
  if not bookkeeping.cost_account_reports_rc_basis(account, account_vat_treatment):
    return mapping_result
  if not any(bookkeeping.is_reverse_charge_basis_leg(line["account_number"]) for line in mapping_result["vat_lines"]):
    return mapping_result
  return {**mapping_result, "vat_lines": [line for line in mapping_result["vat_lines"] if not bookkeeping.is_reverse_charge_basis_leg(line["account_number"])]}


async def apply_account_override(
  session: AsyncSession,
  company_id: UUID,
  account_override: str,
  transaction_amount: Any,
  mapping_result: dict[str, Any],
  vat_explicit: bool,
  *,
  allow_unlisted: bool = False,
) -> dict[str, Any]:
  """Apply the override (mutating `mapping_result` as the TS did) and answer it.

  The account must exist AND be active in the company's chart. Unlike voucher lines, an override is never
  BAS-backfilled: the category mapping's own account is the safe default when the override is wrong.

  VAT lines survive only when the caller stated its VAT intent explicitly (`vat_explicit`). Without it the override
  books GROSS with no auto-VAT line: forgetting the treatment must under-deduct, never over-deduct (VMB accounts,
  ML 2023:200). Overrides onto a balance-sheet class 2 account drop the auto-VAT lines even when explicit, EXCEPT the
  moms-line range 2610-2649 (2650 and 2690 are class 2 but not moms-line accounts).

  A reverse-charge basis pair is left as the category booked it: the caller settles it on the final account afterwards
  (reconcileRcBasisWithChart in rc-basis-reconcile.ts), as every bank-categorization door does.

  Raises on an unknown or inactive account (TX_CATEGORIZE_INVALID_ACCOUNT) or a degenerate same-account entry
  (TX_CATEGORIZE_INVALID_MAPPING), in Swedish. A raised error without a code is a database failure.

  `allow_unlisted` is the proposal preview's: it places an account the chart lacks or has inactive (the review
  activates the person's pick as it books) and reads its class from the number. Every booking leaves it off."""
  try:
    async with session.begin_nested():
      account: Mapping[str, Any] | None = (
        (
          await session.execute(
            text("""
              SELECT account_number, account_class, is_active
              FROM chart_of_accounts WHERE company_id = :c AND account_number = :n
            """),
            {"c": company_id, "n": account_override},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError as error:
    raise Exception(f"Database error: {db_message(error)}") from error

  if not account and not allow_unlisted:
    raise UnusableOverrideError(
      f"Konto {account_override} finns inte i kontoplanen: account_override kräver ett befintligt aktivt konto. "
      + "Skapa det först (gnubok_create_account) eller välj ett annat konto."
    )
  if account and not account["is_active"] and not allow_unlisted:
    raise UnusableOverrideError(
      f"Konto {account_override} är inaktivt i kontoplanen. Aktivera det först (gnubok_update_account med is_active=true) eller välj ett annat konto."
    )

  if transaction_amount < 0:
    mapping_result["debit_account"] = account_override
  else:
    mapping_result["credit_account"] = account_override

  if mapping_result["debit_account"] == mapping_result["credit_account"]:
    raise SameAccountOverrideError(
      f"account_override {account_override} är samma konto som motkontot: verifikatet skulle debitera och kreditera samma konto. Välj ett annat konto."
    )

  override_num = js_parse_int(account_override)
  is_moms_line_account = override_num is not None and 2610 <= override_num <= 2649
  # BAS: the class is the number's first digit, for an account the chart lacks.
  balance_sheet_class_2 = account["account_class"] == 2 if account else account_override.startswith("2")
  if not vat_explicit or (balance_sheet_class_2 and not is_moms_line_account):
    mapping_result["vat_lines"] = []

  return mapping_result
