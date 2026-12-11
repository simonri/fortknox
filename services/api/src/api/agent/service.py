"""Agent services. Stubs for the parts other modules need before agent is ported (PLAN 4.10)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# src/lib/worklist/types.ts NEEDS_DOC_SOURCE_TYPES: the journal source types whose posted entries need underlag (the
# missing-document surfaces verifikat_without_documents and transactions_without_documents share this list). A value
# stub (RULINGS ruling 1): agent owns the worklist and replaces this line when it ports types.ts.
NEEDS_DOC_SOURCE_TYPES: tuple[str, ...] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "webshop_order",
  "inbox_item",
)


class ExpensePayoutDue(TypedDict):
  """src/lib/worklist/types.ts ExpensePayoutDue (type stub, RULINGS ruling 1; keys pinned by
  tests/parity/purchasing/test_parity_purchasing_api04.py): one person's registered utlägg, summed for a payout."""

  key: str  # employee_id, or `owner:<claimant_name trimmed and lower-cased>` for claims without one
  employee_id: str | None
  claimant_name: str
  liability_account: str  # 2893 (AB owner), 2018 (EF owner) or 2820 (employee)
  claim_count: int
  claim_ids: list[str]  # the registered claims behind the total, in expense_date order
  total_sek: float
  oldest_expense_date: str  # ISO date of the oldest unpaid claim


@dataclass(frozen=True, slots=True)
class TicSnapshotResult:
  """src/lib/agent/composer/tic-fetch.ts TicSnapshotResult: the company's TIC snapshot and where it came from."""

  snapshot: dict[str, Any] | None
  source: Literal["cached", "fetched", "fallback"]


async def ensure_tic_snapshot(
  session: AsyncSession, user_id: UUID | str, company_id: UUID | str, *, upgrade_v1: bool = False, timeout_ms: int = 5_000
) -> TicSnapshotResult:
  """src/lib/agent/composer/tic-fetch.ts ensureTicSnapshot: the cached companies.tic_snapshot while fresher than 7
  days (and not a v1 shape when upgrade_v1), else a live TIC /profile fetch persisted on the company ('fetched'), else
  'fallback' with whatever was cached. Accounted's cookieHeader/origin self-fetch parameters have no counterpart: the
  agent module calls the TIC service directly. Accounted passed the caller's RLS-scoped client, which the port must
  replace with predicates on user_id: the companies read finds the row only when user_id is a member of the company
  (caller_is_company_member; otherwise 'fallback' with no cache and no fetch), and the tic_snapshot persist matches
  only when user_id is owner/admin (the companies_update policy, user_is_company_admin), so a plain member still gets
  the fetched snapshot back but writes nothing."""
  raise PortStub("src/lib/agent/composer/tic-fetch.ts:ensureTicSnapshot")


async def check_and_increment_agent_quota(session: AsyncSession, user_id: UUID | str, minute_max: int, day_max: int) -> dict[str, Any]:
  """The `check_and_increment_agent_quota` RPC (db_objects: agent, python_service): atomic per-user minute and day
  quota in agent_rate_counters, answering `{ok}` or `{ok: false, scope, retry_after_sec}`."""
  raise PortStub("function:check_and_increment_agent_quota")


async def community_item_stats(session: AsyncSession) -> list[dict[str, Any]]:
  """The `community_item_stats()` RPC (db_objects: agent, python_service): one row per live, top-level community atom
  (atom_id, kind, author, author_shared, author_verified, votes, used_by, industries), ordered by atom_id. A published
  submission's kind and author win over the atom's trigger_signals."""
  raise PortStub("function:community_item_stats")


# src/lib/worklist/types.ts:NEEDS_DOC_SOURCE_TYPES (stub: value copied verbatim, order kept, RULINGS ruling 1; pinned
# by tests/parity/bookkeeping/test_parity_owner_values.py): the source types whose posted verifikat need an underlag.
NEEDS_DOC_SOURCE_TYPES: tuple[str, ...] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "webshop_order",
  "inbox_item",
)


def session_failure_response(outcome: Any, log: Any, request_id: str) -> Any:
  """src/lib/operations/session.ts sessionFailureResponse: an operation's failure in the dashboard's error envelope
  (errorResponse for a thrown error, else errorResponseFromCode with its code, details and messageSv)."""
  raise PortStub("src/lib/operations/session.ts:sessionFailureResponse")


async def require_company_admin(session: AsyncSession, user_id: UUID, company_id: UUID, message_sv: str) -> Any | None:
  """src/lib/operations/access.ts requireCompanyAdmin: None when the caller is owner/admin of the company (the
  getCompanyRole membership read), else the failure outcome {ok: false, code: 'FORBIDDEN', messageSv, details:
  {required_roles: ['owner', 'admin']}}."""
  raise PortStub("src/lib/operations/access.ts:requireCompanyAdmin")


def is_agents_page_enabled(company_id: str | None) -> bool:
  """src/lib/agent-skills/flag.ts isAgentsPageEnabled: the /agents page rollout. AGENTS_PAGE_COMPANY_IDS unset is on
  everywhere but production, '*' is on for every company, else a comma-separated allowlist (no company: off)."""
  raise PortStub("src/lib/agent-skills/flag.ts:isAgentsPageEnabled")


# src/lib/agent/categorize/read.ts (and read-shape.ts): the assistant's stored reads (transaction_assistant_reads), as
# AssistantRead dicts {transaction_id, underlag_key, has_underlag, account, category, vat_treatment, reverse_charge,
# confidence, model_confidence, agreement, from_candidate, reasoning, candidates, model, updated_at?}. Stubs (PLAN 4.10)
# for banking.api.02 (propose.ts proposeForTransactions, POST /transactions/suggest-categories).


async def load_reads(session: AsyncSession, company_id: Any, transaction_ids: list[str]) -> dict[str, dict[str, Any]]:
  """loadReads: the stored reads of these transactions, keyed by transaction id (confidence as a number, candidates
  [] when null); an empty dict for no ids."""
  raise PortStub("src/lib/agent/categorize/read.ts:loadReads")


def read_is_fresh(read: dict[str, Any], tx: dict[str, Any]) -> bool:
  """readIsFresh (read-shape.ts): a read is fresh while the transaction's document_id is the one it was made with
  (`(read.underlag_key ?? null) === (tx.document_id ?? null)`)."""
  raise PortStub("src/lib/agent/categorize/read-shape.ts:readIsFresh")


def assistant_suggestion_from_read(read: dict[str, Any], tx: dict[str, Any], entity_type: str | None = None) -> dict[str, Any] | None:
  """assistantSuggestionFromRead: the read as a row BookingProposal (source 'assistant'): its account with its name,
  booked as one account with an explicit VAT, the reasoning's first sentence as the description; None when the read
  found no account."""
  raise PortStub("src/lib/agent/categorize/read.ts:assistantSuggestionFromRead")


def merge_assistant_suggestion(proposals: list[dict[str, Any]], suggestion: dict[str, Any]) -> list[dict[str, Any]]:
  """mergeAssistantSuggestion: the list without its earlier 'assistant' entry, the suggestion placed before the first
  catalog proposal when it is at least ASSISTANT_LIKELY, else last."""
  raise PortStub("src/lib/agent/categorize/read.ts:mergeAssistantSuggestion")


async def count_verifikat_missing_document(session: AsyncSession, company_id: UUID | str) -> int:
  """src/lib/worklist/categories.ts countVerifikatMissingDocument: the Att göra row's number of posted verifikat
  without underlag (verifikat_without_documents' total_count with p_limit 1); a failed read is logged and counts 0.
  Stub (PLAN 4.10), needed by purchasing.api.01 (GET /receipt-hunt/agent-handoff)."""
  raise PortStub("src/lib/worklist/categories.ts:countVerifikatMissingDocument")


def score_underlag_candidates(transaction: Mapping[str, Any], items: list[Any]) -> list[dict[str, Any]]:
  """src/lib/agent-context/underlag-candidates.ts scoreUnderlagCandidates: score unmatched inbox items against one
  transaction through the shared receipt matcher and return the strongest few, best first (pure). Each candidate
  {inbox_item_id, document_id, merchant_name, receipt_date, total_amount, vat_amount, currency, confidence,
  amountSource 'total' | 'prominent', matchReasons, channelContext}. Stub (PLAN 4.10), needed by purchasing.api.01
  (lib/receipt-hunt/select.ts, behind the receipt-hunt routes)."""
  raise PortStub("src/lib/agent-context/underlag-candidates.ts:scoreUnderlagCandidates")


def get_risk_level(operation_type: str) -> str:
  """src/lib/pending-operations/risk-tiers.ts getRiskLevel: the risk tier a staged pending operation of this type
  carries. Stub (PLAN 4.10), needed by purchasing.api.01 (lib/receipt-hunt/hunt.ts staging
  attach_document_to_transaction)."""
  raise PortStub("src/lib/pending-operations/risk-tiers.ts:getRiskLevel")


async def vat_review_capture(args: Mapping[str, Any], ctx: Mapping[str, Any]) -> dict[str, Any]:
  """The vatReview agent intent's capture: the VAT period under review (the Swedish year's when none is named)."""
  raise PortStub("src/lib/agent/intents/vat-review.ts:vatReview.capture")


def is_salary_run_late(period_year: int, period_month: int, now: Any = None) -> bool:
  raise PortStub("src/lib/worklist/resume.ts:isSalaryRunLate")


async def count_reconciliation_due(session: AsyncSession, company_id: UUID | str, now: Any = None) -> int:
  raise PortStub("src/lib/worklist/categories.ts:countReconciliationDue")


async def propose_bank_matches_for_arrived_rows(session: AsyncSession, company_id: str, transactions: list[dict[str, Any]]) -> None:
  """src/lib/operations/inbox-bank-match.ts proposeBankMatchesForArrivedRows: offer arrived bank rows to the open inbox
  items they could pay, as proposals. Stub (PLAN 4.10), needed by events.api.03 (the inbox-bank-match consumer of
  transaction.synced)."""
  raise PortStub("src/lib/operations/inbox-bank-match.ts:proposeBankMatchesForArrivedRows")


async def follow_receipts_of_supplier_invoice(session: AsyncSession, company_id: str, user_id: str, supplier_invoice_id: str) -> list[dict[str, Any]]:
  """src/lib/operations/inbox-companion.ts followReceiptsOfSupplierInvoice (ctx = {supabase, companyId, userId, log}):
  move each receipt kept as the settled supplier invoice's companion onto the payment's verifikat. Answers the
  PairedReceiptFollow list (`{status, code?, ...}` each). Stub (PLAN 4.10), needed by events.api.03 (the
  inbox-receipt-follow consumer of supplier_invoice.match_confirmed)."""
  raise PortStub("src/lib/operations/inbox-companion.ts:followReceiptsOfSupplierInvoice")


async def commit_pending_operation(
  session: AsyncSession, user_id: UUID | str, company_id: UUID | str, operation: Mapping[str, Any], *, commit_method: str, actor: Mapping[str, Any]
) -> dict[str, Any]:
  """src/lib/pending-operations/commit.ts commitPendingOperation: the executor every approval door ends in. Answers
  `{status: 'committed', data}` or `{status: 'failed', code, operation_status}`. Stub (PLAN 4.10), needed by
  platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/pending-operations/commit.ts:commitPendingOperation")


async def list_open_suggestions(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """src/lib/suggestions/list.ts listOpenSuggestions: the company's open suggestions (detector, operation_type,
  title, reason, pending_operation_id). Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/suggestions/list.ts:listOpenSuggestions")


async def run_event_detectors(session: AsyncSession, event: Mapping[str, Any]) -> None:
  """src/lib/suggestions/handler.ts runEventDetectors: run the suggestion detectors subscribed to a bus event
  (`{type, payload}`). Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/suggestions/handler.ts:runEventDetectors")


async def load_grant_review(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """src/lib/grants/review.ts loadGrantReview: the "Bokfört enligt regel" review (paused, has_active_grants,
  postings). Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/grants/review.ts:loadGrantReview")


async def stage_grant_revocation(session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, user_label: str, grant_id: str) -> dict[str, Any]:
  """src/lib/grants/actions.ts stageGrantRevocation: stage a revoke_grant pending operation (`{ok, operationId}`).
  Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/grants/actions.ts:stageGrantRevocation")


async def count_inbox_documents(session: AsyncSession, company_id: UUID | str) -> int:
  """src/lib/worklist/categories.ts countInboxDocuments: the Hem count of open inbox documents (one definition,
  lib/documents/inbox-item-state.ts). Stub (PLAN 4.10), needed by platform.tests.08 (inbox item open doors)."""
  raise PortStub("src/lib/worklist/categories.ts:countInboxDocuments")


async def find_underlag_candidates(session: AsyncSession, company_id: UUID | str, transaction: Mapping[str, Any]) -> list[dict[str, Any]]:
  """src/lib/agent-context/underlag-candidates.ts findUnderlagCandidates: the open inbox items whose document can
  still go on a verifikat for the bank row (`{id, date, description, merchant_name, amount, currency}`), each with
  its inbox_item_id. Stub (PLAN 4.10), needed by platform.tests.08 (inbox item open doors)."""
  raise PortStub("src/lib/agent-context/underlag-candidates.ts:findUnderlagCandidates")


async def follow_invoice_with_receipt(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, invoice_item_id: str, receipt_item_id: str
) -> dict[str, Any]:
  """src/lib/operations/inbox-companion.ts followInvoiceWithReceipt, behind POST /api/inkorg/items/{id}/companion:
  the receipt follows its booked invoice onto the same verifikat. Answers the operation outcome (`{ok: true, data:
  {status: completed | waiting | already_done, ...}}` or a refusal). Stub (PLAN 4.10), needed by platform.tests.08
  (inbox item open doors)."""
  raise PortStub("src/lib/operations/inbox-companion.ts:followInvoiceWithReceipt")
