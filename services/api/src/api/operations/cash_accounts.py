# ruff: noqa: E501 (the operations' prose, verbatim)
"""Cash account operations (port of src/lib/operations/cash-accounts.ts): create one of the company's bank and cash accounts by hand,
edit it, make it the primary, choose the default payee account per invoice currency, and move bank-connected accounts to other 19xx
accounts. The rules live in api.cash_accounts.manage and ledger_change. Listing stays the GET /cash-accounts route and
gnubok_list_cash_accounts.

What they answer is a curated account, not the row: balance and available_balance are left out (the bank-reported figures belong to the
list, and the ledger balance to the reports).
"""

from collections.abc import Callable
from dataclasses import replace
from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from api.cash_accounts.ledger_change import change_cash_account_ledgers
from api.cash_accounts.ledger_slots import CURRENCY_LEDGER_DEFAULTS
from api.cash_accounts.manage import (
  CashAccountOperationContext,
  create_card_account,
  create_cash_account,
  set_cash_account_payee_default,
  set_primary_cash_account,
  update_cash_account,
)
from api.common.api_schemas.enums import CurrencySchema
from api.common.api_schemas.settings import (
  CreateCashAccountRequestSchema,
  SetInvoicePayeeDefaultSchema,
  UpdateCashAccountFieldsSchema,
  split_create_cash_account_request,
)
from api.common.invariants.zod import AccountNumberSchema
from api.common.zod import RefineCtx, ZBool, ZInt, ZodModel, ZString, max_len, min_len, parse, uuid, zod_output, zod_refine
from api.operations.types import (
  Fields,
  Operation,
  OperationContext,
  OperationDocs,
  OperationHttpBinding,
  OperationMcpBinding,
  OperationOutcome,
  OperationStage,
  StageTitle,
)

type _Uuid = Annotated[ZString, uuid()]

_CASH_ACCOUNT_ID = "The cash account id (cash_account_id from GET /cash-accounts), not its ledger account."


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────────────────


class CashAccountInput(ZodModel):
  cash_account_id: _Uuid = Field(description=_CASH_ACCOUNT_ID)


class UpdateCashAccountInput(UpdateCashAccountFieldsSchema):
  cash_account_id: _Uuid = Field(description=_CASH_ACCOUNT_ID)

  @zod_refine
  def _sends_a_field(self) -> None:
    ctx = RefineCtx()
    if not self.model_fields_set - {"cash_account_id"}:
      ctx.add("Send at least one field to update.")
    ctx.done()


class SetPayeeDefaultInput(SetInvoicePayeeDefaultSchema):
  currency: CurrencySchema = Field(description='Invoice currency, e.g. "SEK" or "EUR".')
  cash_account_id: _Uuid | None = Field(description="The account to print, or null to clear the default.")


class LedgerMoveInput(CashAccountInput):
  model_config = ConfigDict(extra="forbid")

  # That it is a bank account (19xx) is the service's rule.
  ledger_account: AccountNumberSchema = Field(description="The 19xx account to book on, as a string.")


class ChangeLedgersInput(ZodModel):
  model_config = ConfigDict(extra="forbid")

  accounts: Annotated[list[LedgerMoveInput], min_len(1), max_len(50)]


# ── Answers ──────────────────────────────────────────────────────────────────────────────────────────────────


class PayeeOutput(ZodModel):
  bank_name: ZString | None
  clearing_number: ZString | None
  account_number: ZString | None
  bankgiro: ZString | None
  plusgiro: ZString | None
  swish: ZString | None
  iban: ZString | None = Field(description="The IBAN printed on invoices (may differ from the bank identity iban).")
  bic: ZString | None
  bank_code: ZString | None
  foreign_account_number: ZString | None


class CashAccountOutput(ZodModel):
  cash_account_id: _Uuid
  kind: Literal["bank", "card"] = Field(description="bank: a bank, till or payment-provider account. card: a company card on a liability account.")
  ledger_account: ZString = Field(
    description="BAS account the account books on, as a string: 19xx for a bank account, 2480-2489/2890/2894/2896/2899 for a company card."
  )
  card_issuer: ZString | None = Field(description="Company cards only: the issuer (eurocard, amex, ...).")
  card_last4: list[ZString] | None = Field(description="Company cards only: the last four digits of the cards billed on the statement.")
  name: ZString | None
  currency: ZString
  iban: ZString | None = Field(
    description="The bank identity IBAN (written by the bank sync; on an account typed in by hand, the IBAN typed for it). A bank connection with this IBAN lands on this account."
  )
  source: Literal["enable_banking", "open_payments", "manual", "sie_import"]
  bank_connected: ZBool = Field(description="True when a bank connection holds the account.")
  enabled: ZBool
  is_primary: ZBool
  voucher_series: ZString | None = Field(description="Verifikationsserie override; null follows the per-source default.")
  invoice_payee: ZBool = Field(description="Whether the account may be printed as payee on customer invoices.")
  payee: PayeeOutput


class PayeeDefaultOutput(ZodModel):
  currency: ZString
  cash_account_id: _Uuid


class PayeeDefaultsOutput(ZodModel):
  defaults: list[PayeeDefaultOutput]


class LedgerMoveOutput(ZodModel):
  cash_account_id: _Uuid | None
  name: ZString | None
  iban_last4: ZString | None
  currency: ZString
  from_ledger: ZString | None = Field(description="The ledger account the account books on now.")
  to_ledger: ZString
  booked_rows: ZInt = Field(description="Bank rows already booked: their verifikat stay on from_ledger.")
  unbooked_rows: ZInt = Field(description="Bank rows not booked yet: they book on to_ledger.")
  swapped: ZBool = Field(description="Moved because another account asked for its ledger account.")


class ChangedLedgersOutput(ZodModel):
  connection_id: _Uuid
  moves: list[LedgerMoveOutput]


def _public(row: Fields) -> Fields:
  return {
    "cash_account_id": str(row["id"]),
    "kind": row.get("kind") or "bank",
    "ledger_account": row["ledger_account"],
    "card_issuer": row.get("card_issuer"),
    "card_last4": row.get("card_last4"),
    "name": row.get("name"),
    "currency": row["currency"],
    "iban": row.get("iban"),
    "source": row["source"],
    "bank_connected": row.get("bank_connection_id") is not None,
    "enabled": row.get("enabled") is not False,
    "is_primary": row.get("is_primary") is True,
    "voucher_series": row.get("voucher_series"),
    "invoice_payee": row.get("invoice_payee") is True,
    "payee": {
      "bank_name": row.get("bank_name"),
      "clearing_number": row.get("clearing_number"),
      "account_number": row.get("account_number"),
      "bankgiro": row.get("bankgiro"),
      "plusgiro": row.get("plusgiro"),
      "swish": row.get("swish"),
      "iban": row.get("payee_iban"),
      "bic": row.get("bic"),
      "bank_code": row.get("bank_code"),
      "foreign_account_number": row.get("foreign_account_number"),
    },
  }


def _answer(outcome: OperationOutcome, public: Callable[[Fields], Fields] = _public) -> OperationOutcome:
  """What a write answered, in its public shape; failures and previews pass through."""
  return replace(outcome, data=public(outcome.data)) if outcome.ok and not outcome.dry_run else outcome


# ── Runs ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _context(ctx: OperationContext) -> CashAccountOperationContext:
  return CashAccountOperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user_id, log=ctx.log)


async def _create(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  kind, body = split_create_cash_account_request(parse(CreateCashAccountRequestSchema, input_))
  create = create_card_account if kind == "card" else create_cash_account
  return _answer(await create(_context(ctx), zod_output(body), dry_run=dry_run))


async def _update(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  changes = {key: value for key, value in input_.items() if key != "cash_account_id"}
  return _answer(await update_cash_account(_context(ctx), input_["cash_account_id"], changes, dry_run=dry_run))


async def _set_primary(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return _answer(await set_primary_cash_account(_context(ctx), input_["cash_account_id"], dry_run=dry_run))


async def _set_payee_default(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return _answer(
    await set_cash_account_payee_default(_context(ctx), input_, dry_run=dry_run),
    lambda state: {"defaults": [{"currency": d["currency"], "cash_account_id": str(d["cash_account_id"])} for d in state["defaults"]]},
  )


async def _change_ledgers(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return _answer(
    await change_cash_account_ledgers(_context(ctx), input_["accounts"], dry_run=dry_run),
    lambda changed: {
      "connection_id": changed["connection_id"],
      "moves": [{key: value for key, value in move.items() if key != "uid"} for move in changed["moves"]],
    },
  )


# ── What a staged call says ──────────────────────────────────────────────────────────────────────────────────


def _fixed_title(title: str) -> StageTitle:
  return lambda _input, _preview=None: title


def _create_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"{'Nytt företagskort' if input_.get('kind') == 'card' else 'Nytt bankkonto'}: {input_['name']}"


def _set_payee_default_title(input_: Fields, _preview: Fields | None = None) -> str:
  return f"Betalkonto på fakturor i {input_['currency']}"


def _change_ledgers_title(input_: Fields, _preview: Fields | None = None) -> str:
  accounts = input_.get("accounts")
  count = len(accounts) if isinstance(accounts, list) else 0
  return "Byt bokföringskonto på bankkonto" if count == 1 else f"Byt bokföringskonto på {count} bankkonton"


_META = {"request_id": "req_…", "api_version": "2026-05-12"}
_ACCOUNT_EXAMPLE: Fields = {
  "cash_account_id": "7f3a…",
  "kind": "bank",
  "ledger_account": "1931",
  "card_issuer": None,
  "card_last4": None,
  "name": "Sparkonto",
  "currency": "SEK",
  "iban": "SE4550000000058398257466",
  "source": "manual",
  "bank_connected": False,
  "enabled": True,
  "is_primary": False,
  "voucher_series": None,
  "invoice_payee": True,
  "payee": {
    "bank_name": "SEB",
    "clearing_number": None,
    "account_number": None,
    "bankgiro": "5050-1234",
    "plusgiro": None,
    "swish": None,
    "iban": "SE4550000000058398257466",
    "bic": "ESSESESS",
    "bank_code": None,
    "foreign_account_number": None,
  },
}

CASH_ACCOUNTS_CREATE = Operation(
  id="cash-accounts.create",
  kind="write",
  scope="companies:write",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Create a bank account by hand (no bank connection), with the payee details invoices print, or a company card.",
    description="Adds a manual bank account (cash_accounts, source manual) in a currency, on the next free BAS 19xx ledger account for that currency unless ledger_account (1920-1999) is given, and adds that account to the chart if missing. payee holds what customer invoices print (bankgiro, IBAN, ...); invoice_payee defaults to true. A later bank connection with the same IBAN takes this row over in place. With kind card it adds a company card (företagskort) instead: its statement rows book against a liability account (2480-2489, 2890, 2894, 2896, 2899; the first one no account holds and no verifikat uses unless ledger_account is given), card_issuer is required and payee fields are refused. Owner/admin only. Idempotent. Dry-runnable.",
    use_when="The company has a bank account that is not connected through the bank integration (a savings account, a currency account, a bank without PSD2) and it should appear in Konton, the booking flows or on invoices.",
    do_not_use_for="Connecting a bank (the bank connection flow creates its own accounts), changing an existing account (PATCH /cash-accounts/{id}) or choosing which account invoices print by default (PUT /cash-accounts/payee-defaults).",
    pitfalls=(
      "An IBAN another account of the company already carries returns 409 CASH_ACCOUNT_IBAN_DUPLICATE: one physical account must exist once.",
      "A ledger_account another cash account holds returns 409 CASH_ACCOUNT_LEDGER_TAKEN; omit it to get the next free one.",
      "ledger_account is a STRING in 1920-1999 (\"1931\"), never a number, and never a till (1910-1919) or a PSP clearing account.",
      "A company card (kind card) takes ledger_account in 2480-2489, 2890, 2894, 2896 or 2899 (never 2893), and no payee or invoice_payee: a card is never printed on invoices.",
      "A card purchase is stored with a negative amount (money owed grows), the payment from the bank with a positive one: the company perspective of every cash account.",
      "Owner or admin only: a member key gets 403 FORBIDDEN.",
      "Creating an account does not make it the default payee: set that with PUT /cash-accounts/payee-defaults.",
    ),
    example={
      "request": {"currency": "SEK", "name": "Sparkonto", "payee": {"bank_name": "SEB", "bankgiro": "5050-1234"}},
      "response": {"data": _ACCOUNT_EXAMPLE, "meta": _META},
    },
  ),
  input=CreateCashAccountRequestSchema,
  output=CashAccountOutput,
  error_codes=(
    "FORBIDDEN",
    "CASH_ACCOUNT_IBAN_DUPLICATE",
    "CASH_ACCOUNT_LEDGER_TAKEN",
    "CASH_ACCOUNT_NO_FREE_LEDGER",
    "CARD_ACCOUNT_LEDGER_INVALID",
    "CARD_ACCOUNT_NO_FREE_LEDGER",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/cash-accounts"),
  mcp=OperationMcpBinding(
    name="gnubok_create_cash_account",
    title="Create Cash Account",
    description="Stage a manual bank account (next free 19xx unless ledger_account is given; refused for an IBAN the company has) or, with kind card, a company card on a liability account (2890, 2899, ...). Owner/admin only.",
    keywords=(
      "nytt bankkonto",
      "lägg till bankkonto",
      "sparkonto",
      "valutakonto",
      "manuellt bankkonto",
      "kassakonto",
      "företagskort",
      "kreditkort",
      "kortkonto",
    ),
    stage=OperationStage(pending_type="create_cash_account", title=_create_title),
  ),
  run=_create,
)

CASH_ACCOUNTS_UPDATE = Operation(
  id="cash-accounts.update",
  kind="write",
  scope="companies:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Edit a bank account: verifikationsserie, payee details, name, or turn it on/off.",
    description="Sparse update of one cash account. voucher_series (one letter A-Z, null clears) sets the verifikationsserie for entries booked from the account. The payee fields (bank_name, clearing_number, account_number, bankgiro, plusgiro, swish, iban, bic, bank_code, foreign_account_number), name and invoice_payee decide what customer invoices print; \"\" or null clears a field. enabled=false hides an account no bank connection holds from Konton and the booking flows. The ledger account (POST /cash-accounts/change-ledgers) and the primary flag are not editable here. Idempotent. Dry-runnable.",
    use_when="The company changes bank details customers pay to, wants its own voucher series per bank account, or stops using a manually added account.",
    do_not_use_for="Making an account the primary (POST /cash-accounts/{id}/set-primary), choosing the default payee per currency (PUT /cash-accounts/payee-defaults) or moving a transaction to another account.",
    pitfalls=(
      "Payee fields, name, invoice_payee and enabled are owner/admin only (403 FORBIDDEN); voucher_series alone is open to any writer.",
      "Payee fields on a PSP clearing account or a till return 400 INVOICE_PAYEE_ACCOUNT_INVALID: only 1920-1999 bank accounts print on invoices.",
      "enabled on an account a bank connection holds returns 409 CASH_ACCOUNT_ENABLED_BANK_MANAGED; disabling the primary returns 400 CASH_ACCOUNT_DISABLE_PRIMARY, and one with unbooked transactions 400 CASH_ACCOUNT_DISABLE_UNRESOLVED.",
      "An iban another account already carries (printed or as its bank identity iban, enabled or not) returns 409 CASH_ACCOUNT_IBAN_DUPLICATE with details.existing_cash_account_id. If that account was added by mistake: on it, send enabled=false and iban \"\" (one request is fine). On a disabled account typed in by hand, clearing or changing iban also moves its bank identity iban, which frees the IBAN for the right account.",
      "Changing voucher_series only affects entries booked afterwards; nothing posted is renumbered.",
    ),
    example={"request": {"bankgiro": "5050-1234", "invoice_payee": True}, "response": {"data": _ACCOUNT_EXAMPLE, "meta": _META}},
  ),
  input=UpdateCashAccountInput,
  output=CashAccountOutput,
  error_codes=(
    "CASH_ACCOUNT_NOT_FOUND",
    "FORBIDDEN",
    "INVOICE_PAYEE_ACCOUNT_INVALID",
    "CASH_ACCOUNT_IBAN_DUPLICATE",
    "CASH_ACCOUNT_ENABLED_BANK_MANAGED",
    "CASH_ACCOUNT_DISABLE_PRIMARY",
    "CASH_ACCOUNT_DISABLE_UNRESOLVED",
  ),
  http=OperationHttpBinding(method="PATCH", path="/api/v1/companies/:companyId/cash-accounts/:id", path_params={"id": "cash_account_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_update_cash_account",
    title="Update Cash Account",
    description="Stage an edit of a bank account: voucher_series, the payee details invoices print (bankgiro, IBAN, ...), name, invoice_payee, or enabled. Payee and enabled are owner/admin only. Ledger account: gnubok_change_bank_ledgers.",
    keywords=(
      "ändra bankkonto",
      "bankgiro",
      "betaluppgifter",
      "verifikationsserie bankkonto",
      "stäng av bankkonto",
    ),
    stage=OperationStage(pending_type="update_cash_account", title=_fixed_title("Ändra bankkonto")),
  ),
  run=_update,
)

CASH_ACCOUNTS_SET_PRIMARY = Operation(
  id="cash-accounts.set-primary",
  kind="write",
  scope="companies:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Make a bank account the company's primary.",
    description="The primary is where bookings land when nothing else says which bank account they belong to: the skattekonto counter leg and transactions with no cash account. It must be an enabled SEK giro or bank account (BAS 1920-1999). The flag moves in one transaction and the change is logged with the acting user. Only bookings made afterwards follow the new primary; nothing posted changes. Owner/admin only. Idempotent. Dry-runnable.",
    use_when="The company's main business account is not the one marked primary (typically the seeded 1930).",
    do_not_use_for="Choosing which account invoices print (PUT /cash-accounts/payee-defaults) or moving transactions between accounts.",
    pitfalls=(
      "A disabled, non-SEK or non-bank account (till, PSP clearing) returns 400 CASH_ACCOUNT_PRIMARY_INELIGIBLE with details.reason.",
      "Owner or admin only: a member key gets 403 FORBIDDEN.",
      "Takes no body; the account id is in the path.",
    ),
    example={"response": {"data": {**_ACCOUNT_EXAMPLE, "is_primary": True}, "meta": _META}},
  ),
  input=CashAccountInput,
  output=CashAccountOutput,
  error_codes=(
    "CASH_ACCOUNT_NOT_FOUND",
    "FORBIDDEN",
    "CASH_ACCOUNT_PRIMARY_INELIGIBLE",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/cash-accounts/:id/set-primary", path_params={"id": "cash_account_id"}),
  mcp=OperationMcpBinding(
    name="gnubok_set_primary_cash_account",
    title="Set Primary Cash Account",
    description="Stage making a bank account the company's primary (skattekonto counter leg, owner of transactions with no account). Must be an enabled SEK bank account 1920-1999. Only later bookings follow; owner/admin only.",
    keywords=(
      "primärt bankkonto",
      "huvudkonto",
      "gör primärt",
      "byt huvudbankkonto",
    ),
    stage=OperationStage(pending_type="set_primary_cash_account", title=_fixed_title("Byt primärt bankkonto")),
  ),
  run=_set_primary,
)

CASH_ACCOUNTS_SET_PAYEE_DEFAULT = Operation(
  id="cash-accounts.set-payee-default",
  kind="write",
  scope="companies:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Choose which bank account invoices in a currency tell the customer to pay to.",
    description="Sets (or clears with cash_account_id null) the default payee account for one currency: every new invoice in that currency prints this account's payment details unless the invoice picks another. The account must be a bank account (1920-1999), enabled, flagged invoice_payee, and carry what the currency needs (an IBAN for anything but SEK). Answers every per-currency default after the change. Owner/admin only. Idempotent. Dry-runnable.",
    use_when="The company wants EUR invoices paid to its EUR account, or changes which SEK account customers pay to.",
    do_not_use_for="Editing the bank details themselves (PATCH /cash-accounts/{id}) or the primary account (set-primary).",
    pitfalls=(
      "An account that cannot print for the currency returns 400 INVOICE_PAYEE_ACCOUNT_INVALID with details.reason (not_bank_account, disabled, not_payee, unusable_for_currency).",
      "Invoices already sent keep the payment details they were sent with.",
      "Owner or admin only: a member key gets 403 FORBIDDEN.",
    ),
    example={
      "request": {"cash_account_id": "7f3a…", "currency": "EUR"},
      "response": {"data": {"defaults": [{"cash_account_id": "7f3a…", "currency": "EUR"}]}, "meta": _META},
    },
  ),
  input=SetPayeeDefaultInput,
  output=PayeeDefaultsOutput,
  error_codes=(
    "CASH_ACCOUNT_NOT_FOUND",
    "FORBIDDEN",
    "INVOICE_PAYEE_ACCOUNT_INVALID",
  ),
  http=OperationHttpBinding(method="PUT", path="/api/v1/companies/:companyId/cash-accounts/payee-defaults"),
  mcp=OperationMcpBinding(
    name="gnubok_set_invoice_payee_default",
    title="Set Invoice Payee Default",
    description="Stage choosing which bank account invoices in a currency print as payee (null clears). The account must be an enabled 1920-1999 bank account flagged invoice_payee with details for the currency. Owner/admin only.",
    keywords=(
      "betalningsmottagare",
      "fakturans bankkonto",
      "standardkonto faktura",
      "betala till",
    ),
    stage=OperationStage(pending_type="set_invoice_payee_default", title=_set_payee_default_title),
  ),
  run=_set_payee_default,
)

CASH_ACCOUNTS_CHANGE_LEDGERS = Operation(
  id="cash-accounts.change-ledgers",
  kind="write",
  scope="companies:write",
  risk="medium",
  reversible=True,
  docs=OperationDocs(
    summary="Change which 19xx ledger account bank-connected accounts book on from now on.",
    description="Moves one or more accounts that one bank connection syncs (Enable Banking or Open Payments) to other 19xx ledger accounts, as the dashboard does under Inställningar > Kopplingar. Unbooked bank rows follow the account; posted verifikat stay on the old ledger account (move a balance with a voucher if needed). Another account of the connection on a requested ledger account swaps to the mover's old one. Owner/admin only. Dry-run first: the preview lists each move with booked and unbooked row counts.",
    use_when="A company migrated from another system books its bank on other 19xx accounts than the bank connection chose.",
    do_not_use_for="Accounts typed in by hand or from SIE (no bank connection), or rebooking posted verifikat (gnubok_correct_entry).",
    pitfalls=(
      "All accounts must be synced by one active bank connection: 400 VALIDATION_ERROR with details.reason several_connections or not_bank_connected; a connection not active answers BANK_LEDGER_CHANGE_NOT_ACTIVE.",
      "A ledger account another bank account holds is refused with a sentence naming it; two moves to the same ledger account return BANK_SELECTION_LEDGER_CONFLICT.",
      "Owner or admin only: a member key gets 403 FORBIDDEN.",
    ),
    # A USD account the connection put on the SEK default, moved to the USD one.
    example={
      "request": {"accounts": [{"cash_account_id": "7f3a…", "ledger_account": CURRENCY_LEDGER_DEFAULTS["USD"]}]},
      "response": {
        "data": {
          "connection_id": "0c1d…",
          "moves": [
            {
              "booked_rows": 4,
              "cash_account_id": "7f3a…",
              "currency": "USD",
              "from_ledger": CURRENCY_LEDGER_DEFAULTS["SEK"],
              "iban_last4": None,
              "name": "Valutakonto",
              "swapped": False,
              "to_ledger": CURRENCY_LEDGER_DEFAULTS["USD"],
              "unbooked_rows": 20,
            }
          ],
        },
        "meta": _META,
      },
    },
  ),
  input=ChangeLedgersInput,
  output=ChangedLedgersOutput,
  error_codes=(
    "CASH_ACCOUNT_NOT_FOUND",
    "FORBIDDEN",
    "VALIDATION_ERROR",
    "BANK_LEDGER_CHANGE_NOT_ACTIVE",
    "BANK_SELECTION_LEDGER_CONFLICT",
  ),
  http=OperationHttpBinding(method="POST", path="/api/v1/companies/:companyId/cash-accounts/change-ledgers"),
  mcp=OperationMcpBinding(
    name="gnubok_change_bank_ledgers",
    title="Change Bank Ledger Accounts",
    description="Stage moving bank-connected accounts to other 19xx ledger accounts (e.g. back to the accounts used before a migration). Unbooked rows follow; posted verifikat stay. The preview counts both. Owner/admin only.",
    keywords=(
      "byt bokföringskonto bank",
      "ändra 19xx",
      "bankkonto fel konto",
      "bokföringskonto bankkoppling",
    ),
    stage=OperationStage(pending_type="change_bank_ledgers", title=_change_ledgers_title),
  ),
  run=_change_ledgers,
)

CASH_ACCOUNT_OPERATIONS: tuple[Operation, ...] = (
  CASH_ACCOUNTS_CREATE,
  CASH_ACCOUNTS_UPDATE,
  CASH_ACCOUNTS_SET_PRIMARY,
  CASH_ACCOUNTS_SET_PAYEE_DEFAULT,
  CASH_ACCOUNTS_CHANGE_LEDGERS,
)
