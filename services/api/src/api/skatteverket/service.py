"""Skatteverket services. Stubs for the parts other modules need before skatteverket is ported (PLAN 4.10)."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.companies.service import EntityType


def format_redovisare(org_number: str, entity_type: EntityType) -> str:
  """The SRU/eSKD 12-digit redovisare identity of an org number (via api.common.invariants.to_redovisare12)."""
  raise PortStub("src/lib/skatteverket/format.ts:formatRedovisare")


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


type SkattekontoLinkErrorCode = Literal[
  "TRANSACTION_NOT_FOUND",
  "ALREADY_BOOKED",
  "ROW_IGNORED",
  "ENTRY_NOT_FOUND",
  "ENTRY_ALREADY_LINKED",
  "INVALID_CANDIDATE",
  # A row goes the opposite way to everything the verifikat books on the account: no remainder makes it one event.
  "WRONG_DIRECTION",
  "NOT_LINKED",
  "LINK_RACE",
  # Bank rows on the account-keyed surface: the row's verifikat is its booking, not a link.
  "LINK_IS_BOOKING",
]


class SkattekontoLinkError(Exception):
  """src/lib/skatteverket/skattekonto-link.ts SkattekontoLinkError: a refused skattekonto link, with its stable code
  and, for ENTRY_ALREADY_LINKED, the rows that hold the verifikat. Owner-value stub (RULINGS 1) for reconciliation.api.01's actions and routes, pinned by
  tests/reconciliation/test_owner_stub_values.py; reconciliation's bank paths raise it too, as the TS did."""

  def __init__(self, message: str, code: SkattekontoLinkErrorCode, linked_row_ids: list[str] | None = None) -> None:
    super().__init__(message)
    self.message = message
    self.code = code
    self.linked_row_ids = linked_row_ids


async def link_skattekonto_row(
  session: Any, company_id: Any, transaction_id: str, journal_entry_id: str, *, allow_remainder: bool = False, account: str | None = None
) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts linkSkattekontoRow: link one skattekonto row to a verifikat whose 1630
  movement settles it, or with allow_remainder one that books more; `{skattekonto_transaction_id, journal_entry_id, via,
  remainder}`. Raises SkattekontoLinkError. Stub
  (PLAN 4.10) for reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:linkSkattekontoRow")


async def link_skattekonto_rows(
  session: Any, company_id: Any, transaction_ids: list[str], journal_entry_id: str, *, allow_remainder: bool = False, account: str | None = None
) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts linkSkattekontoRows: link 1-50 rows to one verifikat, all or nothing, the
  group's sum settling it or allow_remainder; `{skattekonto_transaction_ids, journal_entry_id, via, remainder}`. Raises SkattekontoLinkError. Stub
  (PLAN 4.10) for reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:linkSkattekontoRows")


def evaluate_skattekonto_link(
  lines: list[dict[str, Any]] | None, linked_amounts: list[Any], new_amounts: list[Any], *, allow_remainder: bool = False, account: str
) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts evaluateSkattekontoLink: whether rows settle a verifikat on the
  skattekonto account, how, and what they leave on it: `{ok, via, remainder, reason, missing_side?}`. Stub (PLAN 4.10)
  for the amount half of matchPairs' dry run (reconciliation.delta.04)."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:evaluateSkattekontoLink")


def skattekonto_link_refusal(
  evaluation: Mapping[str, Any],
  *,
  entry_net: Any,
  rows_total: Any,
  row_count: int,
  already_linked: int,
  linked_total: Any,
  linked_ids: list[str],
  account: str,
) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts skattekontoLinkRefusal: the refusal for rows that do not settle the
  verifikat, `{message, code}`. Stub (PLAN 4.10) for reconciliation.delta.04."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:skattekontoLinkRefusal")


def skattekonto_entry_net(lines: list[dict[str, Any]] | None, account: str) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts skattekontoEntryNet: a verifikat's net on the skattekonto account and
  whether it has a line there, `{net, has_line}`. Stub (PLAN 4.10) for reconciliation.delta.04."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:skattekontoEntryNet")


async def fetch_rows_linked_to_entries(session: Any, company_id: Any, journal_entry_ids: list[str]) -> list[dict[str, Any]]:
  """src/lib/skatteverket/skattekonto-link.ts fetchRowsLinkedToEntries: the skattekonto rows linked to the verifikat,
  `[{id, journal_entry_id, amount}]`. Raises on a failed read. Stub (PLAN 4.10) for reconciliation.delta.04."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:fetchRowsLinkedToEntries")


async def unlink_skattekonto_row(session: Any, company_id: Any, transaction_id: str) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts unlinkSkattekontoRow: clear one row's link;
  `{skattekonto_transaction_id, previous_journal_entry_id}`. Raises SkattekontoLinkError. Stub (PLAN 4.10) for
  reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:unlinkSkattekontoRow")


async def set_skattekonto_row_ignored(session: Any, company_id: Any, transaction_id: str, ignored: bool) -> dict[str, Any]:
  """src/lib/skatteverket/skattekonto-link.ts setSkattekontoRowIgnored: ignore or restore one row;
  `{skattekonto_transaction_id, is_ignored}`. Raises SkattekontoLinkError. Stub (PLAN 4.10) for
  reconciliation.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-link.ts:setSkattekontoRowIgnored")


async def load_imported_storno_pairs(session: Any, company_id: Any, from_: str, to: str, account: str) -> list[tuple[str, str]]:
  """src/lib/skatteverket/skattekonto-cancelled-entries.ts loadImportedStornoPairs: the imported annulment pairs
  (entry id pairs) among entries touching the skattekonto `account` in [from_, to]. Raises on a read failure. Stub (PLAN 4.10) for
  reconciliation.api.01's skattekonto reconciliation."""
  raise PortStub("src/lib/skatteverket/skattekonto-cancelled-entries.ts:loadImportedStornoPairs")


type SkatteverketConnectionState = Literal["connected", "not_connected", "unknown"]


async def read_skatteverket_connection(session: Any, company_id: Any) -> SkatteverketConnectionState:
  """src/lib/skatteverket/connection-state.ts readSkatteverketConnection: whether the company has a Skatteverket
  connection (a token row of any member, or the verified ombud grant); 'unknown' when the token read fails. Stub
  (PLAN 4.10) for the skattekonto reconciliation, which reads a failure as 'unknown' and keeps the stored saldo."""
  raise PortStub("src/lib/skatteverket/connection-state.ts:readSkatteverketConnection")


def is_skattekonto_row_before_history(row: Mapping[str, Any], opening_date: str | None) -> bool:
  """src/lib/skatteverket/skattekonto-open-rows.ts isSkattekontoRowBeforeHistory: a row that would be open work (booked,
  not linked, not ignored) but for being dated before the ingående balans, which carries it. Ported ahead by
  reconciliation.delta.03."""
  return (
    row["status"] == "booked"
    and not row.get("journal_entry_id")
    and not row.get("is_ignored")
    and opening_date is not None
    and row["transaktionsdatum"] < opening_date
  )


SKATTEKONTO_BANKGIRO = "5050-1055"
"""src/lib/skatteverket/skattekonto-ocr.ts SKATTEKONTO_BANKGIRO: the bankgiro of every payment to the skattekonto. Owner-value stub
(RULINGS 2026-11-15 ruling 1) for banking.api.15, pinned by tests/banking/test_payments_order_prepare_skattekonto.py."""


async def resolve_skattekonto_ocr(session: Any, company_id: Any, org_number: str, entity_type: Any) -> str:
  """skattekonto-ocr.ts resolveSkattekontoOcr: the OCR Skatteverket reported with the synced saldo (extension_data skatteverket /
  skattekonto_balance_snapshot, saldo.ocrNummer: 2 to 25 digits that pass the Luhn check), else generate_skattekonto_ocr, which raises
  FilingIdentityError when the number does not fit the legal form. Stub (PLAN 4.10) for banking.api.15."""
  raise PortStub("src/lib/skatteverket/skattekonto-ocr.ts:resolveSkattekontoOcr")


async def read_reported_skattekonto_saldo(session: Any, company_id: Any) -> dict[str, Any] | None:
  """skattekonto-ocr.ts readReportedSkattekontoSaldo: {saldo, fetched_at (ISO text or None)}, the saldo Skatteverket last reported
  (positive = money on the account); None without a snapshot or a readable saldo. Stub (PLAN 4.10) for banking.api.15."""
  raise PortStub("src/lib/skatteverket/skattekonto-ocr.ts:readReportedSkattekontoSaldo")


def generate_skattekonto_ocr(org_number: str, entity_type: Any) -> str:
  """src/lib/skatteverket/skattekonto-ocr.ts generateSkattekontoOcr: the OCR of a skattekonto payment, the identity
  through to_redovisare12. Stub (tests only: platform.delta.07's org-number-doors test)."""
  raise PortStub("src/lib/skatteverket/skattekonto-ocr.ts:generateSkattekontoOcr")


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


def assign_file_dedup_keys(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """skattekonto-dedup.ts assignFileDedupKeys: `{row, index, dedup_key}` per statement row ({transaktionsdatum,
  transaktionstext, belopp}); a row repeated in the file gets a key of its own by its occurrence. Stub (PLAN 4.10), needed
  by import_export.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-dedup.ts:assignFileDedupKeys")


def partition_file_rows(keyed: Sequence[Mapping[str, Any]], existing: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
  """skattekonto-dedup.ts partitionFileRows: `{to_insert, promotions, duplicates}` by content signature against the stored
  rows, each of which is used at most once; `to_insert` holds the keyed entries, the others `{row, index, existing_id}`.
  Stub (PLAN 4.10), needed by import_export.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-dedup.ts:partitionFileRows")


async def ensure_skattekonto_account_derived(session: AsyncSession, company_id: UUID | str, on_error: Callable[[Exception], Any]) -> str | None:
  """skattekonto-account.ts ensureSkattekontoAccountDerived: store 2012 for a company that has not chosen its skattekonto
  account and whose books run on it. Best effort, never raises. Stub (PLAN 4.10), needed by import_export.api.01."""
  raise PortStub("src/lib/skatteverket/skattekonto-account.ts:ensureSkattekontoAccountDerived")
