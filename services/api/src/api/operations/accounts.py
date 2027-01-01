# ruff: noqa: E501 (the operations' prose, verbatim)
"""Chart of accounts (kontoplan) write operations (port of src/lib/operations/accounts.ts). The rules live in
api.accounts.chart_of_accounts_service and api.vat.oss_account_countries, shared with the dashboard's /bookkeeping/accounts routes.

accounts.create and accounts.update keep the MCP names, pending types and argument names of the tools they replaced, so rows staged
before still commit. Their input schemas are terse on purpose: both tools are in the default tools/list catalogue, whose size is
budgeted. Lengths, digit formats and every business rule are checked in the service; text fields take '' to clear, not null.
"""

from typing import Annotated, Any, Literal

from pydantic import Field, WithJsonSchema

from api.accounts import chart_of_accounts_service as coa
from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.accounts.bas_reference import get_bas_reference
from api.accounts.bas_types import NormalBalance
from api.accounts.chart_of_accounts_service import ChartAccountType
from api.accounts.schemas import ActivateAccountsSchema
from api.common.api_schemas._shared import one_of
from api.common.api_schemas.periods import SetOssAccountCountriesSchema
from api.common.zod import OMIT, ZBool, ZInt, ZNumber, ZodModel, ZString, ZTrue, gte, js_trim, lte, uuid
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome, OperationStage
from api.vat import service as vat_service
from api.vat.account_vat_box import ACCOUNT_VAT_BOXES, AccountVatBox
from api.vat.account_vat_treatment import ACCOUNT_VAT_TREATMENTS, AccountVatTreatment
from api.vat.oss_account_countries import oss_account_countries_title


def _literal(*values: Any) -> tuple[Any, Any]:
  """z.literal([...]): the one issue it raises, and the compact `enum` it serializes as."""
  named = "|".join("null" if value is None else f'"{value}"' if isinstance(value, str) else str(value) for value in values)
  return one_of(values, f"Invalid option: expected one of {named}", "invalid_value"), WithJsonSchema({"enum": list(values)})


type _VatRate = Annotated[float | None, *_literal(0, 0.06, 0.12, 0.25, None)]
type _VatTreatment = Annotated[AccountVatTreatment | None, *_literal(*ACCOUNT_VAT_TREATMENTS, None)]
type _VatBox = Annotated[AccountVatBox | None, *_literal(*ACCOUNT_VAT_BOXES, None)]


class AccountOutput(ZodModel):
  id: Annotated[ZString, uuid()]
  account_number: ZString
  account_name: ZString
  account_class: Annotated[ZInt, gte(0), lte(9)]
  account_group: ZString
  account_type: ChartAccountType
  normal_balance: NormalBalance
  plan_type: ZString | None
  is_active: ZBool
  is_system_account: ZBool
  description: ZString | None
  default_vat_code: ZString | None
  default_vat_rate: ZNumber | None
  default_vat_treatment: AccountVatTreatment | None
  vat_box: AccountVatBox | None
  sru_code: ZString | None
  sort_order: ZInt | None


class CreateAccountInput(ZodModel):
  account_number: Annotated[ZString, Field(description='4-digit number, e.g. "5410".')]
  account_name: ZString = OMIT
  account_type: Annotated[ChartAccountType, Field(description="untaxed_reserves only for 21xx.")] = OMIT
  normal_balance: NormalBalance = OMIT
  description: ZString = OMIT
  default_vat_code: ZString = OMIT
  default_vat_rate: Annotated[_VatRate, Field(description="Fraction (0.25 = 25%). Livsmedel 0.06 from 2026-04-01 through 2027-12-31, then 0.12.")] = OMIT
  default_vat_treatment: _VatTreatment = OMIT
  vat_box: _VatBox = OMIT
  sru_code: ZString = OMIT


class UpdateAccountInput(ZodModel):
  account_number: ZString
  account_name: ZString = OMIT
  description: ZString = OMIT
  default_vat_code: ZString = OMIT
  default_vat_rate: _VatRate = OMIT
  default_vat_treatment: _VatTreatment = OMIT
  vat_box: _VatBox = OMIT
  sru_code: ZString = OMIT
  is_active: ZBool = OMIT


class DeleteAccountInput(ZodModel):
  account_number: ZString


class DeletedAccountOutput(ZodModel):
  deleted: ZTrue
  account_number: ZString


class AccountNumberOutput(ZodModel):
  account_number: ZString


class ActivatedAccountsOutput(ZodModel):
  accounts: list[AccountNumberOutput]
  activated: ZInt
  reactivated: ZInt
  skipped: ZInt
  unknown: list[ZString]


class DeactivateAccountsInput(ActivateAccountsSchema):
  include_used: Annotated[ZBool, Field(description="Also deactivate accounts with journal lines. Default false.")] = OMIT


class DeactivatedAccountsOutput(ZodModel):
  accounts: list[AccountNumberOutput]
  deactivated: ZInt
  skipped_system: list[ZString]
  skipped_used: list[ZString]
  skipped_inactive: ZInt
  unknown: list[ZString]


class OssAccountCountryOutput(ZodModel):
  account_number: ZString
  account_name: ZString
  kind: Literal["sales", "vat"]
  oss_country: ZString | None
  oss_vat_rate: ZNumber | None


class OssAccountCountriesOutput(ZodModel):
  accounts: list[OssAccountCountryOutput]
  updated: ZInt
  unchanged: ZInt


def _create_title(input_: Fields, _preview: Fields | None = None) -> str:
  reference = get_bas_reference(input_["account_number"])
  name = js_trim(input_.get("account_name") or "") or (reference["account_name"] if reference else "")
  return js_trim(f"Nytt konto: {input_['account_number']} {name}")


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await coa.create_account(ctx, input_, dry_run=dry_run)


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes = {key: value for key, value in input_.items() if key != "account_number"}
  return await coa.update_account(ctx, input_["account_number"], changes, dry_run=dry_run)


async def _delete(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await coa.delete_account(ctx, input_["account_number"], dry_run=dry_run)


async def _activate(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await coa.activate_accounts(ctx, input_["account_numbers"], dry_run=dry_run)


async def _deactivate(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await coa.deactivate_accounts(ctx, input_["account_numbers"], input_.get("include_used", False), dry_run=dry_run)


async def _oss_countries(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return await vat_service.set_oss_account_countries(ctx, input_["accounts"], dry_run=dry_run)


_ACCOUNT_EXAMPLE: Fields = {
  "account_class": 5,
  "account_group": "54",
  "account_name": "Förbrukningsinventarier",
  "account_number": "5410",
  "account_type": "expense",
  "default_vat_code": None,
  "default_vat_rate": None,
  "default_vat_treatment": None,
  "description": None,
  "id": "8d0e…",
  "is_active": True,
  "is_system_account": False,
  "normal_balance": "debit",
  "plan_type": "full_bas",
  "sort_order": 5410,
  "sru_code": "7321",
  "vat_box": None,
}
_META = {"request_id": "req_…", "api_version": "2026-05-12"}
# The chart's own OSS sales and OSS output VAT accounts.
_OSS_SALES_EXAMPLE = resolve_account_role(PINNED_JURISDICTION, "oss_sales")
_OSS_VAT_EXAMPLE = resolve_account_role(PINNED_JURISDICTION, "oss_output_vat")

ACCOUNTS_CREATE = Operation(
  id="accounts.create",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Add an account to the chart of accounts (kontoplan).",
    description="Adds an account to the company's kontoplan. A BAS 2026 number needs nothing but the number: name, account_type, normal_balance, description and SRU code are prefilled from the catalogue, and anything you send wins. A number outside BAS 2026 must name account_name, account_type and normal_balance. account_class and account_group derive from the number. A default_vat_treatment without a default_vat_rate derives the booking rate. Idempotent. Dry-runnable.",
    use_when="A verifikat needs an account the chart does not carry: a company-specific sub-account, or a BAS account the company has not used yet.",
    do_not_use_for="Reactivating a deactivated account (PATCH is_active=true, or POST /accounts/activate) or bulk-adding standard BAS accounts (POST /accounts/activate).",
    pitfalls=(
      "account_number is a STRING of exactly 4 digits: \"5410\", not 5410.",
      "The account_type must fit the class, the first digit: 1 asset; 2 equity, liability or untaxed_reserves (21xx only); 3 revenue; 4-7 expense; 8 revenue or expense. A mismatch returns 400 ACCOUNT_TYPE_CLASS_CONFLICT.",
      "A number already in the chart returns 409 ACCOUNT_EXISTS, or ACCOUNT_EXISTS_INACTIVE when it was deactivated: reactivate it instead.",
      "default_vat_rate is a fraction (0, 0.06, 0.12, 0.25), not a percentage.",
      "vat_box (momsruta override) only fits 26xx VAT accounts other than 2650.",
    ),
    example={"request": {"account_number": "5410"}, "response": {"data": _ACCOUNT_EXAMPLE, "meta": _META}},
  ),
  input=CreateAccountInput,
  output=AccountOutput,
  error_codes=(
    "ACCOUNT_EXISTS",
    "ACCOUNT_EXISTS_INACTIVE",
    "ACCOUNT_DETAILS_REQUIRED",
    "ACCOUNT_TYPE_CLASS_CONFLICT",
    "ACCOUNT_VAT_TREATMENT_CLASS",
    "ACCOUNT_VAT_BOX_NOT_VAT_ACCOUNT",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/accounts"),
  mcp=OperationMcpBinding(
    name="gnubok_create_account",
    title="Create Account (Kontoplan)",
    description="Stage a new kontoplan account. BAS 2026 numbers prefill name/type/SRU (overrides win); custom numbers need account_name, account_type, normal_balance. Inactive account? Use gnubok_update_account.",
    visibility="default",
    keywords=(
      "kontoplan",
      "nytt konto",
      "baskonto",
    ),
    stage=OperationStage(pending_type="create_account", title=_create_title),
  ),
  run=_create,
)

ACCOUNTS_UPDATE = Operation(
  id="accounts.update",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Edit or deactivate an account in the chart of accounts.",
    description="Sparse update of one kontoplan account: name, description, VAT defaults (code, booking rate, treatment), momsruta override (vat_box), SRU code and is_active (false deactivates it: history and balances stay, new verifikat cannot use it). An empty string or null clears a text field. The number, class, type and normal balance are fixed: an account that should be something else is a new account. A treatment without a rate derives the booking rate only when none is stored. Idempotent. Dry-runnable.",
    use_when="An account needs a clearer name, other VAT defaults or SRU mapping, or should stop (or start again) being offered for bookings.",
    do_not_use_for="Removing an unused account (DELETE) or deactivating many at once (POST /accounts/deactivate).",
    pitfalls=(
      "The path takes the account number as a STRING, e.g. /accounts/5410.",
      "At least one field must be sent: an empty body returns 400 ACCOUNT_NOTHING_TO_UPDATE.",
      "default_vat_treatment must fit the class (400 ACCOUNT_VAT_TREATMENT_CLASS); null restores the BAS mapping.",
      "vat_box only fits 26xx VAT accounts other than 2650; null restores the BAS momsruta.",
    ),
    example={
      "request": {"account_name": "Verktyg och inventarier"},
      "response": {"data": {**_ACCOUNT_EXAMPLE, "account_name": "Verktyg och inventarier"}, "meta": _META},
    },
  ),
  input=UpdateAccountInput,
  output=AccountOutput,
  error_codes=(
    "ACCOUNT_NOT_FOUND",
    "ACCOUNT_NOTHING_TO_UPDATE",
    "ACCOUNT_VAT_TREATMENT_CLASS",
    "ACCOUNT_VAT_BOX_NOT_VAT_ACCOUNT",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/accounts/:number", path_params={"number": "account_number"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_account",
    title="Update Account (Kontoplan)",
    description="Stage an edit to a kontoplan account (name, description, VAT, vat_box, SRU, is_active).",
    visibility="default",
    keywords=(
      "kontoplan",
      "ändra konto",
      "baskonto",
    ),
    stage=OperationStage(pending_type="update_account", title=lambda input_, _preview=None: f"Uppdatera konto {input_['account_number']}"),
  ),
  run=_update,
)

ACCOUNTS_DELETE = Operation(
  id="accounts.delete",
  kind="write",
  scope="bookkeeping:write",
  risk="medium",
  reversible=False,
  docs=OperationDocs(
    summary="Delete an account nothing has been booked on.",
    description="Removes an account from the kontoplan. Refused for system accounts and for any account with journal lines in this company, on any entry status including drafts (BFL: a verifikat is immutable and its lines must keep resolving to an account). Deactivate those with PATCH is_active=false instead. Idempotent. Dry-runnable.",
    use_when="An account was added by mistake, or an imported chart carries accounts the company never used.",
    do_not_use_for="Retiring an account that has been used: deactivate it (PATCH is_active=false).",
    pitfalls=(
      "An account with any journal line returns 409 ACCOUNT_IN_USE with details.usage_count.",
      "System accounts (seeded at company creation) return 400 ACCOUNT_SYSTEM_DELETE.",
      "A standard BAS account can be re-added later with POST /accounts or POST /accounts/activate.",
    ),
    example={"response": {"data": {"account_number": "5410", "deleted": True}, "meta": _META}},
  ),
  input=DeleteAccountInput,
  output=DeletedAccountOutput,
  error_codes=(
    "ACCOUNT_NOT_FOUND",
    "ACCOUNT_SYSTEM_DELETE",
    "ACCOUNT_IN_USE",
  ),
  http=OperationHttpBinding(method="DELETE", path="/api/v1/companies/:companyId/accounts/:number", path_params={"number": "account_number"}),
  mcp=OperationMcpBinding(
    name="gnubok_delete_account",
    title="Delete Account (Kontoplan)",
    description="Stage deleting a kontoplan account nothing is booked on. Refused for system accounts and any account with journal lines: deactivate it with gnubok_update_account (is_active=false) instead.",
    keywords=(
      "ta bort konto",
      "radera konto",
      "kontoplan",
    ),
    stage=OperationStage(pending_type="delete_account", title=lambda input_, _preview=None: f"Ta bort konto {input_['account_number']}"),
  ),
  run=_delete,
)

ACCOUNTS_ACTIVATE = Operation(
  id="accounts.activate",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Activate BAS accounts in bulk.",
    description="Makes each listed account bookable: a standard BAS 2026 number missing from the chart is added from the catalogue, a deactivated account is reactivated, an active one is skipped. Numbers that are neither in the chart nor in BAS 2026 are reported in `unknown`, not refused: add those one at a time with POST /accounts. Idempotent. Dry-runnable.",
    use_when="A booking failed with ACCOUNTS_NOT_IN_CHART, or you want a set of standard BAS accounts available before importing or booking.",
    do_not_use_for="A company-specific account outside BAS 2026 (POST /accounts with name, type and normal balance).",
    pitfalls=(
      "account_numbers are STRINGS: [\"5410\", \"6570\"].",
      "Up to 2000 numbers per call; duplicates are counted once.",
      "Check `unknown` in the answer: those numbers were not added.",
    ),
    example={
      "request": {"account_numbers": ["5410", "6570"]},
      "response": {"data": {"accounts": [{"account_number": "5410"}], "activated": 1, "reactivated": 0, "skipped": 1, "unknown": []}, "meta": _META},
    },
  ),
  input=ActivateAccountsSchema,
  output=ActivatedAccountsOutput,
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/accounts/activate"),
  mcp=OperationMcpBinding(
    name="gnubok_activate_accounts",
    title="Activate Accounts (Kontoplan)",
    description="Stage activating kontoplan accounts in bulk: BAS 2026 numbers missing from the chart are added from the catalogue, deactivated ones reactivated. Numbers outside BAS come back in unknown.",
    keywords=(
      "aktivera konton",
      "lägg till baskonton",
      "kontoplan",
    ),
    stage=OperationStage(
      pending_type="activate_accounts", title=lambda input_, _preview=None: f"Aktivera konton: {', '.join(input_['account_numbers'])}"[:200]
    ),
  ),
  run=_activate,
)

ACCOUNTS_DEACTIVATE = Operation(
  id="accounts.deactivate",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Deactivate accounts in bulk.",
    description="Deactivates each listed account so it stops being offered for new bookings; history and balances stay. System accounts are always skipped, and accounts with journal lines are skipped unless include_used=true (deactivating a used account hides its balance from the kontoplan). Already inactive numbers are counted, numbers not in the chart reported in `unknown`. Idempotent. Dry-runnable.",
    use_when="Tidying a chart imported from a previous system, where hundreds of accounts were never posted to.",
    do_not_use_for="Removing accounts for good (DELETE /accounts/{number}, unused accounts only).",
    pitfalls=(
      "account_numbers are STRINGS.",
      "include_used defaults to false: used accounts come back in skipped_used.",
      "Reactivate with POST /accounts/activate or PATCH is_active=true.",
    ),
    example={
      "request": {"account_numbers": ["6991", "7699"]},
      "response": {
        "data": {
          "accounts": [{"account_number": "6991"}],
          "deactivated": 1,
          "skipped_inactive": 0,
          "skipped_system": [],
          "skipped_used": ["7699"],
          "unknown": [],
        },
        "meta": _META,
      },
    },
  ),
  input=DeactivateAccountsInput,
  output=DeactivatedAccountsOutput,
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/accounts/deactivate"),
  mcp=OperationMcpBinding(
    name="gnubok_deactivate_accounts",
    title="Deactivate Accounts (Kontoplan)",
    description="Stage deactivating kontoplan accounts in bulk. System accounts are skipped, and used accounts unless include_used=true. History and balances stay.",
    keywords=(
      "inaktivera konton",
      "rensa kontoplan",
      "kontoplan",
    ),
    stage=OperationStage(
      pending_type="deactivate_accounts", title=lambda input_, _preview=None: f"Inaktivera konton: {', '.join(input_['account_numbers'])}"[:200]
    ),
  ),
  run=_deactivate,
)

ACCOUNTS_OSS_COUNTRIES = Operation(
  id="accounts.oss-countries",
  kind="write",
  scope="bookkeeping:write",
  risk="low",
  reversible=True,
  docs=OperationDocs(
    summary="Say which EU country each OSS account is for (unionsordningen).",
    description="Sets the country, and for a sales account the VAT rate, that an OSS account is for, so the OSS underlag places the verifikat booked on it per country and rate without a webshop order behind them. A sales account is a class 3 account with VAT code oss: it takes one other EU country and that country's rate in percent. A VAT account is a 26xx account other than 2650: it takes the country whose OSS output VAT it holds, or EU when one account is shared by every country, and no rate. country null clears the account. Every account is checked before any is written: one that cannot take what it is given refuses the call. No verifikat changes. Idempotent. Dry-runnable.",
    use_when="A company books OSS sales on one account per country and rate (invoices, vouchers booked by hand, a ledger imported from another system) and the OSS underlag lists those verifikat as unaccounted. The underlag's accounts list names the accounts and what their names suggest.",
    do_not_use_for="Webshop orders booked through a Shopify country rule: the order row carries the country. The Swedish momsdeklaration: set default_vat_treatment or vat_box with PATCH /accounts/{number}.",
    pitfalls=(
      "account_number and country are STRINGS. The country is two capital letters (\"DE\") and never SE.",
      "vat_rate is a percentage (19, 25.5), not a fraction, and belongs to sales accounts only.",
      "A class 3 account needs VAT code oss first (PATCH /accounts/{number} default_vat_treatment=oss).",
      "A VAT account that names no country is not read as OSS VAT: the sales booked with it then show no VAT.",
      "The name of an account is only a suggestion: check the country and the rate before setting them.",
    ),
    example={
      "request": {"accounts": [{"account_number": _OSS_SALES_EXAMPLE, "country": "DE", "vat_rate": 19}, {"account_number": _OSS_VAT_EXAMPLE, "country": "EU"}]},
      "response": {
        "data": {
          "accounts": [
            {"account_name": "Försäljning OSS Tyskland 19 %", "account_number": _OSS_SALES_EXAMPLE, "kind": "sales", "oss_country": "DE", "oss_vat_rate": 19},
            {"account_name": "Utgående moms OSS", "account_number": _OSS_VAT_EXAMPLE, "kind": "vat", "oss_country": "EU", "oss_vat_rate": None},
          ],
          "unchanged": 0,
          "updated": 2,
        },
        "meta": _META,
      },
    },
  ),
  input=SetOssAccountCountriesSchema,
  output=OssAccountCountriesOutput,
  error_codes=("ACCOUNT_NOT_FOUND",),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/accounts/oss-countries"),
  mcp=OperationMcpBinding(
    name="gnubok_set_oss_account_countries",
    title="Set OSS Account Countries",
    description="Stage which EU country (and, for a sales account, VAT rate in percent) each OSS account is for, so the OSS underlag places vouchers without an order per country. Read gnubok_get_oss_underlag first: its accounts list names the accounts.",
    keywords=(
      "oss",
      "one stop shop",
      "unionsordningen",
      "konto per land",
      "landskod",
      "momssats per land",
      "kontoplan",
    ),
    stage=OperationStage(
      pending_type="set_oss_account_countries",
      title=lambda input_, _preview=None: oss_account_countries_title([account["account_number"] for account in input_["accounts"]]),
    ),
  ),
  run=_oss_countries,
)

ACCOUNT_OPERATIONS: tuple[Operation, ...] = (
  ACCOUNTS_CREATE,
  ACCOUNTS_UPDATE,
  ACCOUNTS_DELETE,
  ACCOUNTS_ACTIVATE,
  ACCOUNTS_DEACTIVATE,
  ACCOUNTS_OSS_COUNTRIES,
)
