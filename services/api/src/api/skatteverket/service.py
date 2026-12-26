"""Skatteverket services. Stubs for the parts other modules need before skatteverket is ported (PLAN 4.10)."""

from typing import Any, Literal

from api.common.invariants.org_number import to_redovisare12
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.companies.service import EntityType
from api.skatteverket.skattekonto_link import SkattekontoLinkError as SkattekontoLinkError
from api.skatteverket.skattekonto_link import SkattekontoLinkErrorCode as SkattekontoLinkErrorCode
from api.skatteverket.skattekonto_link import evaluate_skattekonto_link as evaluate_skattekonto_link
from api.skatteverket.skattekonto_link import fetch_rows_linked_to_entries as fetch_rows_linked_to_entries
from api.skatteverket.skattekonto_link import link_skattekonto_row as link_skattekonto_row
from api.skatteverket.skattekonto_link import link_skattekonto_rows as link_skattekonto_rows
from api.skatteverket.skattekonto_link import set_skattekonto_row_ignored as set_skattekonto_row_ignored
from api.skatteverket.skattekonto_link import skattekonto_entry_net as skattekonto_entry_net
from api.skatteverket.skattekonto_link import skattekonto_link_refusal as skattekonto_link_refusal
from api.skatteverket.skattekonto_link import unlink_skattekonto_row as unlink_skattekonto_row
from api.skatteverket.skattekonto_ocr import SKATTEKONTO_BANKGIRO as SKATTEKONTO_BANKGIRO
from api.skatteverket.skattekonto_ocr import generate_skattekonto_ocr as generate_skattekonto_ocr
from api.skatteverket.skattekonto_ocr import read_reported_skattekonto_saldo as read_reported_skattekonto_saldo
from api.skatteverket.skattekonto_ocr import resolve_skattekonto_ocr as resolve_skattekonto_ocr
from api.skatteverket.skattekonto_open_rows import is_skattekonto_row_before_history as is_skattekonto_row_before_history

log = create_logger("skatteverket-connection-state")


def format_redovisare(org_number: str, entity_type: EntityType) -> str:
  """The 12-digit redovisare Skatteverket's APIs take (src/lib/skatteverket/format.ts formatRedovisare). Raises
  FilingIdentityError when the number does not fit the legal form."""
  return to_redovisare12(org_number, entity_type)


SKATTEKONTO_ACCOUNT = "1630"
"""src/lib/skatteverket/manual-verifikat-prefill.ts SKATTEKONTO_ACCOUNT: the BAS account of the skattekonto. Owner-value
stub (RULINGS 2026-11-15 ruling 1) for reconciliation.api.01's skattekonto reconciliation, pinned by
tests/reconciliation/test_owner_stub_values.py."""

SKATTEKONTO_ACCOUNT_DEFAULT = SKATTEKONTO_ACCOUNT
"""src/lib/skatteverket/skattekonto-account.ts SKATTEKONTO_ACCOUNT_DEFAULT: the default, and the only account outside
an enskild firma. Owner-value stub (RULINGS 1) for tenancy.delta.02's booking-template routes."""


def template_touches_skattekonto(accounts: list[str | None]) -> bool:
  """skattekonto-account.ts templateTouchesSkattekonto: whether a template names the skattekonto (1630) at all. Ported
  ahead by tenancy.delta.02 (stubs/tenancy.csv)."""
  return any(account == SKATTEKONTO_ACCOUNT_DEFAULT for account in accounts)


def template_skattekonto_account(account: str, skattekonto_account: str | None) -> str:
  """skattekonto-account.ts templateSkattekontoAccount: a template's 1630 on the company's skattekonto account; any
  other account, and every account without a known skattekonto account, kept. Ported ahead by tenancy.delta.02."""
  return skattekonto_account if skattekonto_account and account == SKATTEKONTO_ACCOUNT_DEFAULT else account


async def resolve_skattekonto_account(session: Any, company_id: Any) -> str:
  """skattekonto-account.ts resolveSkattekontoAccount: the company's skattekonto account, 2012 for an enskild firma
  whose company_settings.skattekonto_account is 2012, else 1630; raises when it cannot be read (a reader that guessed
  1630 for a firm on 2012 would book on the wrong account). Ported ahead by tenancy.delta.02 for GET
  /settings/booking-templates (stubs/tenancy.csv): every company that holds a seeded skattekonto pack reads it.

  The SQL function it called is tax's company_skattekonto_account(); the PGRST202/42883 fallback for a deploy ahead of its
  migration has nothing to do here."""
  from api.tax.skattekonto_account import company_skattekonto_account

  try:
    async with session.begin_nested():
      value = await company_skattekonto_account(session, company_id)
  except Exception as e:
    raise RuntimeError(f"Kunde inte läsa skattekontots konto: {e}") from e
  return value if value in (SKATTEKONTO_ACCOUNT_DEFAULT, "2012") else SKATTEKONTO_ACCOUNT_DEFAULT


async def load_imported_storno_pairs(session: Any, company_id: Any, from_: str, to: str, account: str) -> list[tuple[str, str]]:
  """The imported annulment pairs (entry id pairs) among entries touching the skattekonto `account` in [from_, to]
  (skattekonto_cancelled_entries.py). Raises on a read failure."""
  from api.skatteverket import skattekonto_cancelled_entries

  return await skattekonto_cancelled_entries.load_imported_storno_pairs(session, company_id, from_, to, account)


type SkatteverketConnectionState = Literal["connected", "not_connected", "unknown"]


async def read_skatteverket_connection(session: Any, company_id: Any) -> SkatteverketConnectionState:
  """src/lib/skatteverket/connection-state.ts readSkatteverketConnection: a token row of any member, whatever its status (one that needs a
  new BankID login still shows its last saldo), or the verified ombud grant. The saldo snapshot outlives a disconnect, so the
  reconciliation asks here before comparing the books with it. 'unknown' when the token read fails, never "not connected"."""
  from sqlalchemy import text
  from sqlalchemy.exc import DBAPIError

  from api.bookkeeping.rows import pg_error_message
  from api.skatteverket.resolve_auth import has_ombud_read_access

  try:
    async with session.begin_nested():
      found = (await session.execute(text("SELECT 1 FROM skatteverket_tokens WHERE company_id = :c LIMIT 1"), {"c": company_id})).first()
  except DBAPIError as e:
    log.warn("skatteverket token read failed", {"companyId": str(company_id), "error": pg_error_message(e)})
    return "unknown"
  if found:
    return "connected"
  return "connected" if await has_ombud_read_access(session, str(company_id)) else "not_connected"


# src/lib/skatteverket/skattekonto-account-service.ts (skatteverket.api.07): the skattekonto account settings
# operations, needed by /settings/skattekonto-account (tenancy.api.05). Each answers an operation outcome as
# lib/operations/session.ts shapes it ({ok, dryRun, data | preview} or {ok: false, code, details}).


async def get_skattekonto_account_state(ctx: Any) -> Any:
  """skattekonto-account-service.ts getSkattekontoAccountState({supabase, companyId, userId, log})."""
  raise PortStub("src/lib/skatteverket/skattekonto-account-service.ts:getSkattekontoAccountState")


async def set_skattekonto_account(ctx: Any, account: str) -> Any:
  """skattekonto-account-service.ts setSkattekontoAccount(ctx, account)."""
  raise PortStub("src/lib/skatteverket/skattekonto-account-service.ts:setSkattekontoAccount")


async def create_skattekonto_transfer_draft(ctx: Any, input_: Any) -> Any:
  """skattekonto-account-service.ts createSkattekontoTransferDraft(ctx, {entry_date?})."""
  raise PortStub("src/lib/skatteverket/skattekonto-account-service.ts:createSkattekontoTransferDraft")
