"""What a user can do to the company's bank and cash accounts (port of src/lib/cash-accounts/manage.ts with the
remove_cash_account and archive_cash_account RPCs and their helper cash_account_retirement_dependencies, db_objects
banking/python_service; ported early by banking.api.01).

Create one by hand (a bank account or a company card), edit it (verifikationsserie, payee details, name, enabled), make it the primary, remove one that
never became bookkeeping, archive one that must stay, and choose the default payee account per invoice currency. One implementation behind the
dashboard routes (/cash-accounts/**), the v1 operations and the MCP tools, so every door applies the same rules:

  - owner/admin only for everything that decides where customers pay or where unrouted bookings land; the
    verifikationsserie alone is any writer's;
  - payee details only on giro/bank rows (BAS 1920-1999);
  - never the same IBAN on two rows (one physical account twice means a second ledger for the same money). A disabled row
    counts too: a bank connection is matched on its iban whether it is enabled or not. Clearing or changing the IBAN of a
    disabled account typed in by hand moves that bank identity along, so a duplicate added by mistake can let go of it
    (crm#1270);
  - enabled: never a connection-held row, never disable the primary or an account with unbooked transactions;
  - the primary moves only through make_cash_account_primary.

A dry run reads, checks and answers a preview; it writes nothing.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import sqlstate
from api.accounts.usage import get_account_usage_counts
from api.agent import service as operations
from api.cash_accounts import invoice_payee, service
from api.cash_accounts.card_ledger import is_card_ledger_account, suggest_card_ledger
from api.cash_accounts.primary import make_primary, primary_ineligible_reason
from api.common.invariants.uuid import is_uuid
from api.common.zod import js_trim
from api.invoices.service import OperationOutcome
from api.logging import Logger

BANK_ADMIN_MESSAGE = "Bara företagets ägare eller en administratör kan ändra bankkonton och betaluppgifter."
CARD_ADMIN_MESSAGE = "Bara företagets ägare eller en administratör kan lägga till företagskort."

# The keys of UpdateCashAccountSchema that are payee concerns (owner/admin).
PAYEE_KEYS: tuple[str, ...] = (
  "name",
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
  "invoice_payee",
)

_NOT_FOUND = OperationOutcome(ok=False, code="CASH_ACCOUNT_NOT_FOUND")
_JS_WS = re.compile(r"[\s   -     　﻿]")


@dataclass(frozen=True, slots=True)
class CashAccountOperationContext:
  """lib/operations/types.ts OperationContext."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID
  log: Logger


def _failed(error: BaseException) -> OperationOutcome:
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


async def _require_admin(ctx: CashAccountOperationContext, message: str = BANK_ADMIN_MESSAGE) -> OperationOutcome | None:
  return await operations.require_company_admin(ctx.session, ctx.user_id, ctx.company_id, message)


def _blank_to_null(values: Mapping[str, Any]) -> dict[str, Any]:
  """'' from a cleared form field clears the column: the same as null."""
  return {key: (None if value == "" else value) for key, value in values.items()}


def _iban_key(value: str | None) -> str | None:
  if not value:
    return None
  stripped = _JS_WS.sub("", value).upper()
  return stripped or None


async def _read(ctx: CashAccountOperationContext, cash_account_id: str, columns: str) -> dict[str, Any] | None:
  """`.from('cash_accounts').select(columns).eq('company_id').eq('id').maybeSingle()`, in a savepoint so a failed
  read leaves the request's transaction usable."""
  async with ctx.session.begin_nested():
    row = (
      (await ctx.session.execute(text(f"SELECT {columns} FROM cash_accounts WHERE company_id = :c AND id = :id"), {"c": ctx.company_id, "id": cash_account_id}))
      .mappings()
      .one_or_none()
    )
  return dict(row) if row else None


# ── Create ───────────────────────────────────────────────────────────────────────────────────────────────────


async def create_cash_account(ctx: CashAccountOperationContext, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """A bank account typed in by hand (no bank connection). Gets the next free 19xx slot for its currency unless one
  is given, and the chart row that number needs. Owner/admin: it becomes a printable payee. `input_` is the parsed
  CreateCashAccountSchema body (absent keys absent)."""
  denied = await _require_admin(ctx)
  if denied:
    return denied

  request = {
    "name": input_["name"],
    "currency": input_["currency"],
    "ledger_account": input_.get("ledger_account"),
    "invoice_payee": input_.get("invoice_payee"),
    "payee": _blank_to_null(input_.get("payee") or {}),
  }

  try:
    async with ctx.session.begin_nested():
      planned = await invoice_payee.plan_manual_bank_account(ctx.session, ctx.company_id, request)
  except Exception as e:
    ctx.log.error("cash account create plan failed", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
    return _failed(e)
  if not planned["ok"]:
    if planned["reason"] == "ledger_taken":
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_LEDGER_TAKEN", details={"ledger_account": planned["ledger_account"]})
    if planned["reason"] == "iban_duplicate":
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_IBAN_DUPLICATE", details={"existing_cash_account_id": planned["cash_account_id"]})
    return OperationOutcome(ok=False, code="CASH_ACCOUNT_NO_FREE_LEDGER", details={"currency": input_["currency"]})

  plan = planned["plan"]
  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "name": invoice_payee._js_trim(input_["name"]),
        "currency": plan["currency"],
        "ledger_account": plan["ledger_account"],
        "ledger_auto_picked": not input_.get("ledger_account"),
        "invoice_payee": True if input_.get("invoice_payee") is None else input_["invoice_payee"],
        "source": "manual",
        "iban": plan["iban"],
      },
    )

  try:
    async with ctx.session.begin_nested():
      account = await invoice_payee.insert_manual_bank_account(ctx.session, ctx.company_id, ctx.user_id, request, plan)
  except Exception as e:
    ctx.log.error("cash_accounts create failed", error=repr(e))  # noqa: TRY400
    return _failed(e)
  return OperationOutcome(ok=True, data=account, created=True)


async def create_card_account(ctx: CashAccountOperationContext, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """A company card (företagskort): a cash account of kind 'card' whose statement rows book against a liability account
  (api.cash_accounts.card_ledger). Owner/admin, like a bank account: it decides where card purchases settle. The ledger is
  the one asked for, or the suggestion: the first card ledger no cash account holds and no verifikat uses, so the card
  stays reconcilable against its statement (2890 only when unused). Adds the chart row the ledger needs, as the bank path
  does. No verifikat is created. `input_` is the parsed CreateCardAccountSchema body (absent keys absent)."""
  denied = await _require_admin(ctx, CARD_ADMIN_MESSAGE)
  if denied:
    return denied

  requested_raw = input_.get("ledger_account")
  requested = (js_trim(requested_raw) or None) if isinstance(requested_raw, str) else None
  # The schema holds the allowlist; checked again here because the database CHECK would otherwise be the first to say so,
  # as a 500.
  if requested is not None and not is_card_ledger_account(requested):
    return OperationOutcome(ok=False, code="CARD_ACCOUNT_LEDGER_INVALID", details={"ledger_account": requested})

  try:
    async with ctx.session.begin_nested():
      taken = {
        r.ledger_account for r in (await ctx.session.execute(text("SELECT ledger_account FROM cash_accounts WHERE company_id = :c"), {"c": ctx.company_id}))
      }
  except Exception as e:
    return _failed(e)

  if requested is not None:
    if requested in taken:
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_LEDGER_TAKEN", details={"ledger_account": requested})
    ledger = requested
  else:
    try:
      async with ctx.session.begin_nested():
        usage = await _load_card_ledger_usage(ctx)
    except Exception as e:
      ctx.log.error("card ledger usage lookup failed", error=repr(e))  # noqa: TRY400 - logged as the TS log.error did
      return _failed(e)
    suggested = suggest_card_ledger(taken, usage)["ledger"]
    if suggested is None:
      return OperationOutcome(ok=False, code="CARD_ACCOUNT_NO_FREE_LEDGER")
    ledger = suggested

  name = js_trim(input_["name"])
  currency = input_["currency"].upper()
  card_last4 = input_.get("card_last4") or None
  voucher_series = input_.get("voucher_series")

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "name": name,
        "kind": "card",
        "currency": currency,
        "ledger_account": ledger,
        "ledger_auto_picked": requested is None,
        "card_issuer": input_["card_issuer"],
        "card_last4": card_last4,
        "voucher_series": voucher_series,
        "source": "manual",
      },
    )

  try:
    async with ctx.session.begin_nested():
      await invoice_payee.ensure_chart_account(ctx.session, ctx.company_id, ctx.user_id, ledger, name)
      row = (
        (
          await ctx.session.execute(
            text("""
              INSERT INTO cash_accounts (
                company_id, ledger_account, currency, name, kind, card_issuer, card_last4, voucher_series, enabled, is_primary, invoice_payee, source
              ) VALUES (:c, :ledger, :currency, :name, 'card', :issuer, CAST(:last4 AS text[]), :series, true, false, false, 'manual')
              RETURNING *
            """),
            {
              "c": ctx.company_id,
              "ledger": ledger,
              "currency": currency,
              "name": name,
              "issuer": input_["card_issuer"],
              "last4": card_last4,
              "series": voucher_series,
            },
          )
        )
        .mappings()
        .one()
      )
  except Exception as e:
    # Another card or account took the ledger between the read and the write.
    if isinstance(e, IntegrityError) and sqlstate(e) == "23505":
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_LEDGER_TAKEN", details={"ledger_account": ledger})
    ctx.log.error("card account create failed", error=repr(e))  # noqa: TRY400
    return _failed(e)
  return OperationOutcome(ok=True, data=dict(row), created=True)


async def _load_card_ledger_usage(ctx: CashAccountOperationContext) -> dict[str, dict[str, int]]:
  """How many journal lines each card ledger candidate already carries in this company (any status, the kontoplan's own
  usage aggregate). A ledger absent from the answer is unused."""
  counts = await get_account_usage_counts(ctx.session, ctx.company_id)
  return {r["account_number"]: {"lines": int(r["usage_count"] or 0)} for r in counts if is_card_ledger_account(r["account_number"])}


# ── Update ───────────────────────────────────────────────────────────────────────────────────────────────────


async def update_cash_account(ctx: CashAccountOperationContext, cash_account_id: str, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Three independent concerns on one of the company's accounts: the verifikationsserie override (any writer), the
  payee fields + name + invoice_payee (owner/admin, bank-type rows only) and enabled (owner/admin, never a
  connection-held row, never disabling the primary or an account with unbooked transactions). `input_` holds only
  the keys the body supplied."""
  if not is_uuid(cash_account_id):
    return _NOT_FOUND
  session, company_id = ctx.session, ctx.company_id

  payee_update: dict[str, Any] = {key: (None if input_[key] == "" else input_[key]) for key in PAYEE_KEYS if key in input_}
  touches_payee = bool(payee_update)
  has_enabled = "enabled" in input_

  # enabled rides the payee gate: it is one of the three conditions for an account to print on invoices.
  if touches_payee or has_enabled:
    denied = await _require_admin(ctx)
    if denied:
      return denied

  verified = False
  # The bank identity (iban) a disabled, hand-typed account takes along with its printed IBAN; unset leaves the column alone.
  moves_identity = False
  new_iban: str | None = None
  if touches_payee:
    try:
      existing = await _read(ctx, cash_account_id, "id, ledger_account, iban, payee_iban, enabled, source, bank_connection_id")
    except Exception as e:
      return _failed(e)
    if existing is None:
      return _NOT_FOUND
    if not invoice_payee.is_bank_cash_account(existing):
      return OperationOutcome(ok=False, code="INVOICE_PAYEE_ACCOUNT_INVALID", details={"cash_account_id": cash_account_id, "reason": "not_bank_account"})
    verified = True

    # A new printed IBAN must not be another row's account. Only checked when the IBAN actually changes: a healed twin may
    # still carry this row's own IBAN, and re-saving the form must not trip over it.
    new_iban = _iban_key(payee_update.get("iban"))
    typed_identity = _iban_key(existing["iban"])
    checks_twin = new_iban is not None and new_iban not in (typed_identity, _iban_key(existing["payee_iban"]))

    # An account typed in by hand got the typed IBAN as its bank identity too (insert_manual_bank_account), and nothing
    # else ever showed or edited that column. While the account is in use the identity stays: a later bank connection with
    # that IBAN takes the row over in place, and printing no IBAN does not make it another account. Once it is turned off
    # (here or in the same request), writing its printed IBAN takes the identity along, or a duplicate added by mistake
    # keeps the IBAN from the real account for good (crm#1270). Never a row a bank holds or held (source), and never an
    # identity another row shares: that is the twin of a bank-fed account and stays the bank's word.
    follows_identity = (
      "iban" in payee_update
      and typed_identity is not None
      and new_iban != typed_identity
      and existing["source"] == "manual"
      and existing["bank_connection_id"] is None
      and (input_["enabled"] if input_.get("enabled") is not None else existing["enabled"]) is False
    )

    if checks_twin or follows_identity:
      try:
        async with ctx.session.begin_nested():
          others = (
            (
              await session.execute(
                text("SELECT id, iban, payee_iban FROM cash_accounts WHERE company_id = :c AND id <> :id ORDER BY created_at, id"),
                {"c": company_id, "id": cash_account_id},
              )
            )
            .mappings()
            .all()
          )
      except Exception as e:
        return _failed(e)
      carrier = next((o for o in others if new_iban is not None and new_iban in (_iban_key(o["iban"]), _iban_key(o["payee_iban"]))), None)
      if checks_twin and carrier is not None:
        return OperationOutcome(ok=False, code="CASH_ACCOUNT_IBAN_DUPLICATE", details={"existing_cash_account_id": str(carrier["id"])})
      moves_identity = follows_identity and carrier is None and all(_iban_key(o["iban"]) != typed_identity for o in others)

  async def explain_enabled_refusal() -> OperationOutcome | None:
    """Why set_enabled() would refuse this row; None when it would not."""
    try:
      row = await _read(ctx, cash_account_id, "id, is_primary, bank_connection_id")
    except Exception as e:
      return _failed(e)
    if row is None:
      return _NOT_FOUND
    if row["bank_connection_id"] is not None:
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_ENABLED_BANK_MANAGED", details={"cash_account_id": cash_account_id})
    if input_.get("enabled") is False and row["is_primary"]:
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_DISABLE_PRIMARY", details={"cash_account_id": cash_account_id})
    return None

  if has_enabled:
    refusal = await explain_enabled_refusal()
    if refusal:
      return refusal
    verified = True
    try:
      if input_["enabled"] is False and await service.has_open_transactions(session, company_id, cash_account_id):
        return OperationOutcome(ok=False, code="CASH_ACCOUNT_DISABLE_UNRESOLVED", details={"cash_account_id": cash_account_id})
    except Exception as e:
      return _failed(e)

  if dry_run:
    if not verified:
      try:
        async with ctx.session.begin_nested():
          if await _read(ctx, cash_account_id, "id") is None:
            return _NOT_FOUND
      except Exception as e:
        return _failed(e)
    changes: dict[str, Any] = {**payee_update}
    if "voucher_series" in input_:
      changes["voucher_series"] = input_["voucher_series"]
    if has_enabled:
      changes["enabled"] = input_["enabled"]
    if moves_identity:
      changes["bank_identity_iban"] = new_iban
    return OperationOutcome(ok=True, dry_run=True, preview={"cash_account_id": cash_account_id, "changes": changes})

  updated: dict[str, Any] | None = None
  try:
    async with ctx.session.begin_nested():
      if "voucher_series" in input_:
        updated = await service.set_voucher_series(session, company_id, cash_account_id, input_["voucher_series"])
        if updated is None:
          return _NOT_FOUND
      if touches_payee:
        updated = await invoice_payee.update_cash_account_payee(session, company_id, cash_account_id, payee_update)
      if has_enabled:
        updated = await service.set_enabled(session, company_id, cash_account_id, input_["enabled"])
        if updated is None:
          return (await explain_enabled_refusal()) or _NOT_FOUND
      # Last, so a request that also turns the account off has done so. The UPDATE re-checks the row: one a bank took over
      # or someone turned back on in between keeps its identity.
      if moves_identity:
        moved = await invoice_payee.set_typed_account_identity(session, company_id, cash_account_id, new_iban)
        if moved is not None:
          updated = moved
          ctx.log.info("cash account bank identity follows its typed IBAN", companyId=str(company_id), cashAccountId=cash_account_id, cleared=new_iban is None)
  except Exception as e:
    ctx.log.error("cash_accounts update failed", error=repr(e))  # noqa: TRY400
    return _failed(e)

  if updated is None:
    return _NOT_FOUND
  return OperationOutcome(ok=True, data=updated)


# ── Primary ──────────────────────────────────────────────────────────────────────────────────────────────────


async def set_primary_cash_account(ctx: CashAccountOperationContext, cash_account_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Make one of the company's accounts its primary: the skattekonto __PRIMARY_SEK__ counter leg and the owner of
  transactions with no cash_account_id. Only through make_cash_account_primary. Only bookings made after the call
  follow the new primary; nothing posted is read or written."""
  if not is_uuid(cash_account_id):
    return _NOT_FOUND
  denied = await _require_admin(ctx)
  if denied:
    return denied

  if dry_run:
    try:
      row = await _read(ctx, cash_account_id, "id, ledger_account, currency, enabled, is_primary")
    except Exception as e:
      return _failed(e)
    if row is None:
      return _NOT_FOUND
    reason = primary_ineligible_reason(row)
    if reason:
      return OperationOutcome(ok=False, code="CASH_ACCOUNT_PRIMARY_INELIGIBLE", details={"cash_account_id": cash_account_id, "reason": reason})
    return OperationOutcome(
      ok=True, dry_run=True, preview={"cash_account_id": cash_account_id, "ledger_account": row["ledger_account"], "already_primary": row["is_primary"]}
    )

  try:
    result = await make_primary(ctx.session, ctx.company_id, cash_account_id)
  except Exception as e:
    ctx.log.error("cash_accounts make primary failed", error=repr(e))  # noqa: TRY400
    return _failed(e)
  if result.ok:
    return OperationOutcome(ok=True, data=result.account)
  if result.reason == "not_found":
    return _NOT_FOUND
  # The database's own owner/admin check: the membership changed between the read above and the call.
  if result.reason == "forbidden":
    return OperationOutcome(ok=False, code="FORBIDDEN", details={"required_roles": ["owner", "admin"]})
  return OperationOutcome(ok=False, code="CASH_ACCOUNT_PRIMARY_INELIGIBLE", details={"cash_account_id": cash_account_id, "reason": result.reason})


# ── Remove ───────────────────────────────────────────────────────────────────────────────────────────────────

type CashAccountRemovalRefusal = Literal["bank_connected", "primary", "booked", "ignored", "match_history", "in_use", "ledger_history"]

# One registered error per refusal: its message carries the way out.
CASH_ACCOUNT_REMOVAL_CODES: dict[str, str] = {
  "bank_connected": "CASH_ACCOUNT_REMOVE_BANK_CONNECTED",
  "primary": "CASH_ACCOUNT_REMOVE_PRIMARY",
  "booked": "CASH_ACCOUNT_REMOVE_BOOKED",
  "ignored": "CASH_ACCOUNT_REMOVE_IGNORED",
  "match_history": "CASH_ACCOUNT_REMOVE_MATCH_HISTORY",
  "in_use": "CASH_ACCOUNT_REMOVE_IN_USE",
  "ledger_history": "CASH_ACCOUNT_REMOVE_LEDGER_HISTORY",
}


class CashAccountRpcError(Exception):
  """A `RAISE EXCEPTION ... USING ERRCODE` of a ported RPC, shaped as the supabase-js error the TS read: `code` is
  the SQLSTATE, the message the raised text (errorResponse maps a PT409 through DB_CONFLICTS)."""

  def __init__(self, message: str, code: str, detail: str | None = None) -> None:
    super().__init__(message)
    self.code = code
    self.detail = detail


RETIREMENT_DEPENDENCIES_SQL = """array_remove(ARRAY[
          CASE WHEN c.invoice_payee OR EXISTS (
            SELECT 1 FROM jsonb_each_text(to_jsonb(c)) f
            WHERE f.key = ANY (ARRAY['payee_iban','bank_name','clearing_number','account_number',
              'bankgiro','plusgiro','swish','bic','bank_code','foreign_account_number'])
              AND nullif(btrim(f.value), '') IS NOT NULL
          ) THEN 'invoice-configuration' END,
          CASE WHEN EXISTS (SELECT 1 FROM invoice_payee_defaults d
            WHERE d.company_id = :c AND d.cash_account_id = c.id) THEN 'invoice-default' END,
          CASE WHEN EXISTS (SELECT 1 FROM invoices i
            WHERE i.company_id = :c AND i.payment_cash_account_id = c.id) THEN 'invoice-reference' END,
          CASE WHEN EXISTS (SELECT 1 FROM account_reconciliations r
            WHERE r.company_id = :c AND r.account_key = 'bank:' || c.id::text) THEN 'reconciliation' END,
          CASE WHEN EXISTS (SELECT 1 FROM account_reconciliation_attachments r
            WHERE r.company_id = :c AND r.account_key = 'bank:' || c.id::text) THEN 'reconciliation-attachment' END
        ], NULL)"""
"""The cash_account_retirement_dependencies body as a text[] expression over the cash_accounts row `c` of company
`:c`. plan_cash_account_twins evaluates it inside its one snapshot statement."""


async def cash_account_retirement_dependencies(session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str) -> list[str] | None:
  """The cash_account_retirement_dependencies(p_company_id, p_cash_account_id) SQL helper: what keeps the row itself
  alive once its transactions could go (None when there is no such row)."""
  row = (
    await session.execute(
      text(f"SELECT {RETIREMENT_DEPENDENCIES_SQL} FROM cash_accounts c WHERE c.company_id = :c AND c.id = :id"),
      {"c": company_id, "id": cash_account_id},
    )
  ).first()
  return list(row[0]) if row is not None and row[0] is not None else None


async def cash_account_refusal_detail(
  session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, ledger_account: str, dependencies: list[str] | None = None
) -> str:
  """The cash_account_refusal_detail(p_company_id, p_cash_account_id, p_ledger_account, p_dependencies) SQL helper: the
  DETAIL of a selection refusal, naming the row it is about and that row's bank connection
  (api.cash_accounts.selection_refusal reads it)."""
  return (
    await session.execute(
      text(r"""
        SELECT jsonb_strip_nulls(jsonb_build_object(
          'ledger_account', CAST(:ledger AS text),
          'dependencies', to_jsonb(CAST(:deps AS text[])),
          'cash_account', (
            SELECT jsonb_build_object(
              'id', c.id,
              'ledger_account', c.ledger_account,
              'name', nullif(btrim(c.name), ''),
              'iban_last4', right(nullif(upper(regexp_replace(c.iban, '\s', '', 'g')), ''), 4),
              'currency', c.currency,
              'enabled', c.enabled,
              'bank_connection_id', c.bank_connection_id,
              'bank_name', nullif(btrim(b.bank_name), ''),
              'connection_status', b.status,
              'connection_live', b.id IS NOT NULL AND b.status <> 'revoked' AND b.superseded_by IS NULL)
            FROM public.cash_accounts c
            LEFT JOIN public.bank_connections b ON b.company_id = c.company_id AND b.id = c.bank_connection_id
            WHERE c.company_id = :c AND c.id = :id)))::text"""),
      {"c": str(company_id), "id": str(cash_account_id), "ledger": ledger_account, "deps": dependencies},
    )
  ).scalar_one()


async def remove_cash_account_rpc(
  session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, user_id: UUID | str | None, dry_run: bool
) -> dict[str, Any]:
  """The remove_cash_account(p_company_id, p_cash_account_id, p_user_id, p_dry_run) RPC, statement for statement.
  The actor is the session's user (auth.uid()); without one (Accounted's service role) `user_id`. Raises
  CashAccountRpcError 42501 for a caller who is not owner/admin and PT409 CASH_ACCOUNT_OPERATION_BUSY when a row
  slipped past the locks."""
  c, ca = company_id, cash_account_id
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none() or user_id

  role = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c, "u": actor})).scalar_one_or_none()
  if role is None or role not in ("owner", "admin"):
    raise CashAccountRpcError("CASH_ACCOUNT_REMOVE_ADMIN_ONLY: only company owners and admins can remove a bank account", "42501")

  if dry_run:
    row = (await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c AND id = :id"), {"c": c, "id": ca})).mappings().one_or_none()
  else:
    await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
    row = (
      (await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c AND id = :id FOR UPDATE"), {"c": c, "id": ca})).mappings().one_or_none()
    )
  if row is None:
    return {"ok": False, "reason": "not_found"}

  if row["bank_connection_id"] is not None:
    revoked = (
      await session.execute(
        text("SELECT 1 FROM bank_connections b WHERE b.company_id = :c AND b.id = :b AND b.status = 'revoked'"), {"c": c, "b": row["bank_connection_id"]}
      )
    ).first()
    if revoked is None:
      return {"ok": False, "reason": "bank_connected"}

  if row["is_primary"]:
    return {"ok": False, "reason": "primary"}

  # Lock every row before any anchor predicate reads it (promotion's order).
  if not dry_run:
    await session.execute(text("SELECT 1 FROM transactions WHERE company_id = :c AND cash_account_id = :id ORDER BY id FOR UPDATE"), {"c": c, "id": ca})

  counts = (
    await session.execute(
      text("""
        SELECT
          count(*) AS transactions,
          count(*) FILTER (
            WHERE NOT public.cash_transaction_is_movable(:c, t.id)
               OR EXISTS (SELECT 1 FROM supplier_invoices s WHERE s.company_id = :c AND s.transaction_id = t.id)
               OR t.id IN (SELECT w.legacy_transaction_id FROM webshop_orders w
                            WHERE w.company_id = :c AND w.legacy_transaction_id IS NOT NULL)
          ) AS booked,
          count(*) FILTER (WHERE t.is_ignored) AS ignored,
          count(*) FILTER (WHERE EXISTS (SELECT 1 FROM payment_match_log p WHERE p.transaction_id = t.id)) AS match_history,
          count(*) FILTER (
            WHERE t.document_id IS NOT NULL
               OR t.receipt_id IS NOT NULL
               OR EXISTS (SELECT 1 FROM invoice_inbox_items i WHERE i.company_id = :c AND i.matched_transaction_id = t.id)
               OR EXISTS (SELECT 1 FROM receipts r WHERE r.matched_transaction_id = t.id)
          ) AS underlag
        FROM transactions t
        WHERE t.company_id = :c AND t.cash_account_id = :id
      """),
      {"c": c, "id": ca},
    )
  ).one()

  if counts.booked > 0:
    return {"ok": False, "reason": "booked", "transactions": counts.booked}
  if counts.ignored > 0:
    return {"ok": False, "reason": "ignored", "transactions": counts.ignored}
  if counts.match_history > 0:
    return {"ok": False, "reason": "match_history", "transactions": counts.match_history}

  dependencies = await cash_account_retirement_dependencies(session, c, ca) or []
  if dependencies:
    return {"ok": False, "reason": "in_use", "dependencies": dependencies}

  ledger_history = (
    await session.execute(
      text("""
        SELECT 1 FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number = :ledger
        LIMIT 1
      """),
      {"c": c, "ledger": row["ledger_account"]},
    )
  ).first()
  if ledger_history is not None:
    return {"ok": False, "reason": "ledger_history", "ledger_account": row["ledger_account"]}

  if dry_run:
    return {
      "ok": True,
      "dry_run": True,
      "cash_account_id": str(row["id"]),
      "ledger_account": row["ledger_account"],
      "transactions": counts.transactions,
      "underlag": counts.underlag,
    }

  obligations = (
    await session.execute(
      text("""
        UPDATE agreement_obligations o SET status = 'expected', transaction_id = NULL, matched_basis = NULL, matched_at = NULL
        WHERE o.company_id = :c AND o.transaction_id IN (SELECT t.id FROM transactions t WHERE t.company_id = :c AND t.cash_account_id = :id)
      """),
      {"c": c, "id": ca},
    )
  ).rowcount
  deleted = (await session.execute(text("DELETE FROM transactions t WHERE t.company_id = :c AND t.cash_account_id = :id"), {"c": c, "id": ca})).rowcount

  # transactions.cash_account_id is ON DELETE SET NULL: a row left behind would silently move to the primary.
  left = (await session.execute(text("SELECT 1 FROM transactions WHERE company_id = :c AND cash_account_id = :id LIMIT 1"), {"c": c, "id": ca})).first()
  if left is not None:
    raise CashAccountRpcError("CASH_ACCOUNT_OPERATION_BUSY", "PT409")

  await session.execute(text("DELETE FROM cash_accounts WHERE company_id = :c AND id = :id"), {"c": c, "id": ca})
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      SELECT :actor, :c, 'DELETE', 'cash_accounts', :id, :actor,
        jsonb_build_object(
          'id', CAST(:id AS uuid), 'name', CAST(:name AS text), 'ledger_account', CAST(:ledger AS text), 'currency', CAST(:currency AS text),
          'source', CAST(:source AS text), 'enabled', CAST(:enabled AS boolean), 'voucher_series', CAST(:series AS text),
          'bank_connection_id', CAST(:bank AS uuid), 'created_at', CAST(:created AS timestamptz)
        ),
        jsonb_build_object(
          'name', CAST(:name AS text), 'ledger_account', CAST(:ledger AS text), 'deleted_transactions', CAST(:deleted AS integer),
          'released_underlag', CAST(:underlag AS integer), 'released_obligations', CAST(:obligations AS integer)
        ),
        'Bank account removed with its unbooked transactions (none booked, matched, linked or ignored)'
    """),
    {
      "actor": actor,
      "c": c,
      "id": row["id"],
      "name": row["name"],
      "ledger": row["ledger_account"],
      "currency": row["currency"],
      "source": row["source"],
      "enabled": row["enabled"],
      "series": row["voucher_series"],
      "bank": row["bank_connection_id"],
      "created": row["created_at"],
      "deleted": deleted,
      "underlag": counts.underlag,
      "obligations": obligations,
    },
  )
  return {
    "ok": True,
    "dry_run": False,
    "cash_account_id": str(row["id"]),
    "ledger_account": row["ledger_account"],
    "deleted_transactions": deleted,
    "released_underlag": counts.underlag,
    "released_obligations": obligations,
  }


async def remove_cash_account(ctx: CashAccountOperationContext, cash_account_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Remove a bank account that never became bookkeeping, with its transactions, in one transaction (#3130). What
  qualifies is decided inside remove_cash_account_rpc; a refusal names the reason and changes nothing. Underlag is
  never deleted, only unpaired from the removed rows. A dry run answers the same checks and what would go."""
  if not is_uuid(cash_account_id):
    return _NOT_FOUND
  denied = await _require_admin(ctx)
  if denied:
    return denied

  try:
    async with ctx.session.begin_nested():
      result = await remove_cash_account_rpc(ctx.session, ctx.company_id, cash_account_id, ctx.user_id, dry_run)
  except CashAccountRpcError as e:
    # The database's own owner/admin check: the membership changed between the read above and the call.
    if e.code == "42501":
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=BANK_ADMIN_MESSAGE, details={"required_roles": ["owner", "admin"]})
    ctx.log.error("cash_accounts remove failed", error=repr(e))  # noqa: TRY400
    # Passed through as is: a PT409 CASH_ACCOUNT_OPERATION_BUSY maps to its own retryable code.
    return _failed(e)
  except Exception as e:
    ctx.log.error("cash_accounts remove failed", error=repr(e))  # noqa: TRY400
    return _failed(e)

  if not result["ok"]:
    if result["reason"] == "not_found":
      return _NOT_FOUND
    rest = {k: v for k, v in result.items() if k not in ("ok", "reason")}
    reason = result["reason"]
    return OperationOutcome(
      ok=False, code=CASH_ACCOUNT_REMOVAL_CODES.get(reason, "UNKNOWN_ERROR"), details={"cash_account_id": cash_account_id, "reason": reason, **rest}
    )
  if result["dry_run"]:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "cash_account_id": result["cash_account_id"],
        "ledger_account": result["ledger_account"],
        "transactions": result["transactions"],
        "underlag": result["underlag"],
      },
    )
  ctx.log.info("cash account removed", companyId=str(ctx.company_id), cashAccountId=cash_account_id, deletedTransactions=result["deleted_transactions"])
  return OperationOutcome(
    ok=True,
    data={
      "cash_account_id": result["cash_account_id"],
      "ledger_account": result["ledger_account"],
      "deleted_transactions": result["deleted_transactions"],
      "released_underlag": result["released_underlag"],
      "released_obligations": result["released_obligations"],
    },
  )


# ── Archive ──────────────────────────────────────────────────────────────────────────────────────────────────

type CashAccountArchiveRefusal = Literal["already_archived", "bank_connected", "primary", "invoice_payee", "removable"]

# Connection and primary keep removal's codes: the same way out applies.
CASH_ACCOUNT_ARCHIVE_CODES: dict[str, str] = {
  "already_archived": "CASH_ACCOUNT_ARCHIVE_ALREADY",
  "bank_connected": "CASH_ACCOUNT_REMOVE_BANK_CONNECTED",
  "primary": "CASH_ACCOUNT_REMOVE_PRIMARY",
  "invoice_payee": "CASH_ACCOUNT_ARCHIVE_INVOICE_PAYEE",
  "removable": "CASH_ACCOUNT_ARCHIVE_REMOVABLE",
}

_KEPT_BY_REMOVAL = ("booked", "ignored", "match_history", "in_use", "ledger_history")


async def archive_cash_account_rpc(
  session: AsyncSession, company_id: UUID | str, cash_account_id: UUID | str, user_id: UUID | str | None, dry_run: bool
) -> dict[str, Any]:
  """The archive_cash_account(p_company_id, p_cash_account_id, p_user_id, p_dry_run) RPC, statement for statement: turns
  off a bank account removal must keep, every row kept. Removal's own dry run decides, so the two never disagree. Raises
  CashAccountRpcError 42501 for a caller who is not owner/admin. The actor is the session's user, else `user_id`."""
  c, ca = company_id, cash_account_id
  actor = (await session.execute(text("SELECT app.current_user_id()"))).scalar_one_or_none() or user_id

  role = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c, "u": actor})).scalar_one_or_none()
  if role is None or role not in ("owner", "admin"):
    raise CashAccountRpcError("CASH_ACCOUNT_ARCHIVE_ADMIN_ONLY: only company owners and admins can archive a bank account", "42501")

  if not dry_run:
    await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": c})
  row = (
    (
      await session.execute(
        text(f"SELECT * FROM cash_accounts WHERE company_id = :c AND id = :id{'' if dry_run else ' FOR UPDATE'}"),
        {"c": c, "id": ca},
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    return {"ok": False, "reason": "not_found"}
  if not row["enabled"]:
    return {"ok": False, "reason": "already_archived"}

  # The same reading of "held by a live connection" as remove_cash_account.
  if row["bank_connection_id"] is not None:
    revoked = (
      await session.execute(
        text("SELECT 1 FROM bank_connections b WHERE b.company_id = :c AND b.id = :b AND b.status = 'revoked'"), {"c": c, "b": row["bank_connection_id"]}
      )
    ).first()
    if revoked is None:
      return {"ok": False, "reason": "bank_connected"}
  if row["is_primary"]:
    return {"ok": False, "reason": "primary"}
  is_default = (
    await session.execute(text("SELECT 1 FROM invoice_payee_defaults d WHERE d.company_id = :c AND d.cash_account_id = :id LIMIT 1"), {"c": c, "id": ca})
  ).first()
  if row["invoice_payee"] or is_default is not None:
    return {"ok": False, "reason": "invoice_payee"}

  # One rule for both paths: removal's own checks decide whether the account must be kept. Its dry run neither locks nor
  # writes.
  removal = await remove_cash_account_rpc(session, c, ca, user_id, True)
  if removal["ok"]:
    return {"ok": False, "reason": "removable"}
  reason = removal["reason"]
  if reason not in _KEPT_BY_REMOVAL:
    # not_found, bank_connected or primary as removal reads them.
    return removal

  open_transactions = (
    await session.execute(
      text("""SELECT count(*) FROM transactions t
               WHERE t.company_id = :c AND t.cash_account_id = :id AND t.journal_entry_id IS NULL AND NOT COALESCE(t.is_ignored, false)"""),
      {"c": c, "id": ca},
    )
  ).scalar_one()
  result = {
    "ok": True,
    "dry_run": dry_run,
    "cash_account_id": str(row["id"]),
    "ledger_account": row["ledger_account"],
    "kept_because": reason,
    "open_transactions": open_transactions,
  }
  if dry_run:
    return result

  await session.execute(text("UPDATE cash_accounts SET enabled = false WHERE company_id = :c AND id = :id"), {"c": c, "id": ca})
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description)
      VALUES (
        :actor, :c, 'UPDATE', 'cash_accounts', :id, :actor,
        jsonb_build_object('enabled', true),
        jsonb_build_object(
          'enabled', false, 'archived', true, 'name', CAST(:name AS text), 'ledger_account', CAST(:ledger AS text),
          'kept_because', CAST(:reason AS text), 'open_transactions', CAST(:open AS integer)
        ),
        'Bank account archived: turned off, every transaction kept (removal refused: ' || CAST(:reason AS text) || ')'
      )
    """),
    {"actor": actor, "c": c, "id": row["id"], "name": row["name"], "ledger": row["ledger_account"], "reason": reason, "open": open_transactions},
  )
  return result


async def archive_cash_account(ctx: CashAccountOperationContext, cash_account_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Archive a bank account that removal must keep (PH 222): a mistaken connection whose ledger already holds history, or
  with a row booked, ignored or matched. The account is turned off, so it leaves Konton and the booking flows; every row
  stays and nothing posted is touched. Decided inside archive_cash_account_rpc; a refusal names the reason and changes
  nothing. The data is `{cash_account_id, ledger_account, kept_because, open_transactions}`."""
  if not is_uuid(cash_account_id):
    return _NOT_FOUND
  denied = await _require_admin(ctx)
  if denied:
    return denied

  try:
    async with ctx.session.begin_nested():
      result = await archive_cash_account_rpc(ctx.session, ctx.company_id, cash_account_id, ctx.user_id, dry_run)
  except Exception as e:
    if isinstance(e, CashAccountRpcError) and e.code == "42501":
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=BANK_ADMIN_MESSAGE, details={"required_roles": ["owner", "admin"]})
    ctx.log.error("cash_accounts archive failed", error=repr(e))  # noqa: TRY400
    return _failed(e)

  if not result["ok"]:
    reason = result["reason"]
    if reason == "not_found":
      return _NOT_FOUND
    rest = {k: v for k, v in result.items() if k not in ("ok", "reason")}
    return OperationOutcome(
      ok=False, code=CASH_ACCOUNT_ARCHIVE_CODES.get(reason, "UNKNOWN_ERROR"), details={"cash_account_id": cash_account_id, "reason": reason, **rest}
    )
  archived = {k: result[k] for k in ("cash_account_id", "ledger_account", "kept_because", "open_transactions")}
  if result["dry_run"]:
    return OperationOutcome(ok=True, dry_run=True, preview=archived)
  ctx.log.info("cash account archived", companyId=str(ctx.company_id), cashAccountId=cash_account_id, keptBecause=result["kept_because"])
  return OperationOutcome(ok=True, data=archived)


# ── Per-currency payee default ───────────────────────────────────────────────────────────────────────────────


async def set_cash_account_payee_default(ctx: CashAccountOperationContext, input_: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Set (or clear with None) which account an invoice in `currency` prints as payee when the invoice does not
  choose. The account must be printable for the currency: bank-type, enabled, flagged as payee, with the identifiers
  the currency needs. The mirror trigger rewrites the legacy company_settings map from the chosen account."""
  currency = input_["currency"]
  cash_account_id = input_.get("cash_account_id")
  denied = await _require_admin(ctx)
  if denied:
    return denied

  if cash_account_id:
    try:
      account = await _read(ctx, cash_account_id, "*")
    except Exception as e:
      ctx.log.error("invoice payee default account lookup failed", error=repr(e))  # noqa: TRY400
      return _failed(e)
    if account is None:
      return _NOT_FOUND
    bank = invoice_payee.is_bank_cash_account(account)
    if not bank or not invoice_payee.is_usable_invoice_payee(account, currency):
      reason = (
        "not_bank_account" if not bank else "disabled" if not account["enabled"] else "not_payee" if not account["invoice_payee"] else "unusable_for_currency"
      )
      return OperationOutcome(
        ok=False, code="INVOICE_PAYEE_ACCOUNT_INVALID", details={"cash_account_id": cash_account_id, "currency": currency, "reason": reason}
      )

  if dry_run:
    return OperationOutcome(
      ok=True, dry_run=True, preview={"currency": currency, "cash_account_id": cash_account_id, "action": "set" if cash_account_id else "clear"}
    )

  try:
    async with ctx.session.begin_nested():
      await invoice_payee.set_invoice_payee_default(ctx.session, ctx.company_id, currency, cash_account_id)
      state = await invoice_payee.load_invoice_payee_state(ctx.session, ctx.company_id)
  except Exception as e:
    ctx.log.error("invoice payee default set failed", error=repr(e))  # noqa: TRY400
    return _failed(e)
  return OperationOutcome(ok=True, data=state)
