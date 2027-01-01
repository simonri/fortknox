"""Agent services. Stubs for the parts other modules need before agent is ported (PLAN 4.10)."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, NoReturn, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.purchase_category_accounts import SE_PURCHASE_CATEGORY_PACK
from api.agent.categorize.read import assistant_suggestion_from_read as assistant_suggestion_from_read
from api.agent.categorize.read import load_reads as load_reads
from api.agent.categorize.read_shape import read_is_fresh as read_is_fresh
from api.agent.pending.reject import reject_pending_operations as reject_pending_operations
from api.bookkeeping.accruals_accounts import is_interim_balance_account
from api.bookkeeping.result_account_ranges import is_bas_result_account
from api.common.dates import today_iso_stockholm
from api.common.invariants.zod import AccountNumberSchema as AccountNumber
from api.common.invariants.zod import SaneIsoDateSchema as SaneIsoDate
from api.common.port_stub import PortStub
from api.common.structured_errors import get_error_entry
from api.common.zod import OMIT, ZInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, refine, trim, uuid
from api.money import round_ore_double, to_double
from api.supplier_invoices.purchase_categories import PurchaseCategoryCode

log = structlog.get_logger("agent")

# src/lib/operations/access.ts COMPANY_ADMIN_ROLES: the roles that manage a company (owner/admin). A value stub
# (RULINGS ruling 1; pinned by tests/tenancy/test_owner_value_stubs.py): agent replaces this line when it ports access.ts.
COMPANY_ADMIN_ROLES: tuple[str, ...] = ("owner", "admin")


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
  # Why a fallback has no fresh profile: TIC has no company under the number ('not_found'), or it could not be asked
  # ('unavailable': TIC off, budget spent, timeout, upstream error, no org number).
  reason: Literal["not_found", "unavailable"] | None = None


async def ensure_tic_snapshot(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  *,
  upgrade_v1: bool = False,
  timeout_ms: int = 5_000,
  purpose: str | None = None,
  require_keys: Sequence[str] = (),
) -> TicSnapshotResult:
  """src/lib/agent/composer/tic-fetch.ts ensureTicSnapshot: the cached companies.tic_snapshot while fresher than 7
  days (and not a v1 shape when upgrade_v1, and holding every key of require_keys), else a live TIC /profile fetch
  persisted on the company ('fetched'), else 'fallback' with whatever was cached. Accounted's cookieHeader/origin self-fetch parameters have no counterpart: the
  agent module calls the TIC service directly. Accounted passed the caller's RLS-scoped client, which the port must
  replace with predicates on user_id: the companies read finds the row only when user_id is a member of the company
  (caller_is_company_member; otherwise 'fallback' with no cache and no fetch), and the tic_snapshot persist matches
  only when user_id is owner/admin (the companies_update policy, user_is_company_admin), so a plain member still gets
  the fetched snapshot back but writes nothing."""
  raise PortStub("src/lib/agent/composer/tic-fetch.ts:ensureTicSnapshot")


async def recover_stuck_committing_operations(
  session: AsyncSession, *, log: Any = None, now: datetime | None = None, failure_level: Literal["warn", "error"] = "error"
) -> dict[str, int]:
  """src/lib/pending-operations/recover-stuck-committing.ts recoverStuckCommittingOperations: resolve the approvals left
  in 'committing' for more than 15 minutes, across companies. Answers `scanned`, `committed`, `unknown` and `skipped`;
  `failure_level` is the log level of a row skipped because its probe or write failed."""
  raise PortStub("src/lib/pending-operations/recover-stuck-committing.ts:recoverStuckCommittingOperations")


async def _count_request(session: AsyncSession, user_id: UUID | str, kind: str, key: str) -> int:
  counted = await session.execute(
    text("""
      INSERT INTO agent_rate_counters (user_id, window_kind, window_key, count) VALUES (CAST(:user_id AS uuid), :kind, :key, 1)
      ON CONFLICT (user_id, window_kind, window_key) DO UPDATE SET count = agent_rate_counters.count + 1, updated_at = now()
      RETURNING count
    """),
    {"user_id": str(user_id), "kind": kind, "key": key},
  )
  return int(counted.scalar_one())


async def _uncount_request(session: AsyncSession, user_id: UUID | str, kind: str, key: str) -> None:
  await session.execute(
    text("UPDATE agent_rate_counters SET count = count - 1 WHERE user_id = CAST(:user_id AS uuid) AND window_kind = :kind AND window_key = :key"),
    {"user_id": str(user_id), "kind": kind, "key": key},
  )


async def check_and_increment_agent_quota(session: AsyncSession, user_id: UUID | str, minute_max: int, day_max: int) -> dict[str, Any]:
  """The `check_and_increment_agent_quota` RPC (db_objects: agent, python_service): atomic per-user minute and day
  quota in agent_rate_counters, answering `{ok}` or `{ok: false, scope, retry_after_sec}`.

  It commits on its own, as the RPC did: the count stands when the request fails, and no counter row stays locked through
  the model call that follows. Its caller guard (a signed-in caller spends only their own quota) has no counterpart: every
  route passes its own signed-in user."""
  from api.supplier_invoices.inbox_common import own_sessions

  now = datetime.now(UTC)
  minute, day = now.strftime("%Y-%m-%dT%H:%M"), today_iso_stockholm(now)
  async with own_sessions(session)() as own, own.begin():
    # 1) Minute window: burst guard.
    if await _count_request(own, user_id, "minute", minute) > minute_max:
      await _uncount_request(own, user_id, "minute", minute)
      return {"ok": False, "scope": "minute", "retry_after_sec": 60}
    # 2) Day window: slow-drip backstop, only checked once minute passes.
    if await _count_request(own, user_id, "day", day) > day_max:
      # Both counters are rolled back: the request did not go through.
      await _uncount_request(own, user_id, "day", day)
      await _uncount_request(own, user_id, "minute", minute)
      return {"ok": False, "scope": "day", "retry_after_sec": 3600}
  return {"ok": True}


_COMMUNITY_ITEM_STATS = text("""
    WITH items AS (
      SELECT a.id, a.trigger_signals FROM agent_atom_registry a
      WHERE a.tier = 'community' AND a.is_active AND a.mcp_exposed AND a.parent_atom_id IS NULL
    ),
    listing AS (
      SELECT DISTINCT ON (cs.published_atom_id)
        cs.published_atom_id AS atom_id, cs.kind, cs.author_handle,
        EXISTS (
          SELECT 1 FROM teams t
          WHERE t.kind = 'byra' AND t.id = COALESCE(cs.team_id, (SELECT c.team_id FROM companies c WHERE c.id = cs.company_id))
        ) AS verified
      FROM company_skills cs JOIN items i ON i.id = cs.published_atom_id
      WHERE cs.share_status = 'published'
      ORDER BY cs.published_atom_id, cs.reviewed_at DESC NULLS LAST, cs.id
    ),
    effective AS (
      SELECT i.id,
        COALESCE(l.kind, i.trigger_signals->>'kind', 'workflow') AS kind,
        COALESCE(l.author_handle, i.trigger_signals->>'author') AS author,
        COALESCE(l.verified, false) AS verified,
        COALESCE(ARRAY(SELECT jsonb_array_elements_text(
          CASE WHEN jsonb_typeof(i.trigger_signals->'industries') = 'array' THEN i.trigger_signals->'industries' ELSE CAST('[]' AS jsonb) END
        )), CAST('{}' AS text[])) AS industries
      FROM items i LEFT JOIN listing l ON l.atom_id = i.id
    ),
    authors AS (
      SELECT e.author, count(*) AS shared FROM effective e WHERE e.author IS NOT NULL GROUP BY e.author
    ),
    upvotes AS (
      SELECT f.atom_id, (count(*) FILTER (WHERE f.vote)) AS votes
      FROM community_feedback f JOIN items i ON i.id = f.atom_id
      GROUP BY f.atom_id
    ),
    loads AS (
      SELECT e.data->>'slug' AS atom_id, (count(DISTINCT e.company_id)) AS companies
      FROM event_log e
      WHERE e.event_type = 'mcp.skill_loaded' AND e.created_at > now() - interval '180 days'
        AND e.data->>'slug' LIKE 'community/%'
      GROUP BY 1
    )
    SELECT e.id AS atom_id, e.kind, e.author,
      COALESCE(au.shared, 0) AS author_shared, e.verified AS author_verified,
      COALESCE(an.votes, 0) AS votes, COALESCE(lo.companies, 0) AS used_by,
      e.industries
    FROM effective e
    LEFT JOIN authors au ON au.author = e.author
    LEFT JOIN upvotes an ON an.atom_id = e.id
    LEFT JOIN loads lo ON lo.atom_id = e.id
    ORDER BY e.id
""")


async def community_item_stats(session: AsyncSession) -> list[dict[str, Any]]:
  """The `community_item_stats()` RPC (db_objects: agent, python_service): one row per live, top-level community atom
  (atom_id, kind, author, author_shared, author_verified, votes, used_by, industries), ordered by atom_id. A published
  submission's kind and author win over the atom's trigger_signals. Counts across all companies, never whose they are."""
  return [dict(row) for row in (await session.execute(_COMMUNITY_ITEM_STATS)).mappings()]


# src/lib/worklist/types.ts:NEEDS_DOC_SOURCE_TYPES (stub: value copied verbatim, order kept, RULINGS ruling 1; pinned
# by tests/documents/test_agent_stub_values.py): the source types whose posted verifikat need an underlag.
NEEDS_DOC_SOURCE_TYPES: tuple[str, ...] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "webshop_order",
  "pos_daily_sales",
  "inbox_item",
)


def session_failure_response(outcome: Any, log: Any, request_id: str, *, write_failure_codes: Sequence[str] = ()) -> Any:
  """src/lib/operations/session.ts sessionFailureResponse: an operation's failure in the dashboard's error envelope
  (errorResponse for a thrown error, else errorResponseFromCode with its code, details and messageSv). A code in
  `write_failure_codes` is a failed database write: its own envelope with the database reason under details.reason.

  Ported ahead by tenancy.delta.02 (stubs/tenancy.csv): the settings save's BOOKKEEPING_LOCK_REOPENS_FILED_VAT refusal
  answers through it. The outcome is any of the ports' outcome shapes (attributes or the TS keys)."""
  from api.common.error_messages import get_error_message
  from api.common.errors import error_response, error_response_from_code
  from api.common.js_error import UNDEFINED

  def field(*names: str) -> Any:
    for name in names:
      value = outcome.get(name) if isinstance(outcome, Mapping) else getattr(outcome, name, None)
      if value is not None:
        return value
    return None

  code = field("code")
  error = field("error")
  details = field("details")
  message_sv = field("message_sv", "messageSv")
  message_en = field("message_en", "messageEn")
  if code in write_failure_codes:
    return error_response_from_code(code, log, request_id=request_id, details={"reason": get_error_message(error)})
  if error is not None:
    return error_response(error, log, request_id=request_id, details=details if details is not None else UNDEFINED)
  return error_response_from_code(
    code,
    log,
    request_id=request_id,
    details=details if details is not None else UNDEFINED,
    message_sv=message_sv or None,
    message_en=message_en if message_sv and message_en else None,
    remediation=field("remediation") or None,
  )


async def require_company_admin(session: AsyncSession, user_id: UUID, company_id: UUID, message_sv: str) -> Any | None:
  """src/lib/operations/access.ts requireCompanyAdmin: None when the caller is owner/admin of the company (the
  getCompanyRole membership read), else the failure OperationOutcome (ok False, code FORBIDDEN, message_sv, details
  {required_roles: ['owner', 'admin']}), the shape the ports' callers read. Ported ahead by tenancy.delta.02 (stubs/tenancy.csv) for writeCompanySettings,
  which the logo and invoice-font routes write through."""
  from api.auth.service import get_company_role
  from api.invoices.service import OperationOutcome

  result = await get_company_role(session, user_id, company_id=company_id)
  if result.ok and result.role in COMPANY_ADMIN_ROLES:
    return None
  return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=message_sv, details={"required_roles": list(COMPANY_ADMIN_ROLES)})


def is_agents_page_enabled(company_id: str | None) -> bool:
  """src/lib/agent-skills/flag.ts isAgentsPageEnabled: the /agents page rollout. AGENTS_PAGE_COMPANY_IDS unset is on
  everywhere but production, '*' is on for every company, else a comma-separated allowlist (no company: off)."""
  raise PortStub("src/lib/agent-skills/flag.ts:isAgentsPageEnabled")


def candidate_from_proposal(p: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/agent/categorize/candidates.ts candidateFromProposal: a booking proposal as the account candidate the
  tier-2 selector reasons over, `{account, label, vatTreatment, vatUnknown?, source, confidence, matchReason?}`. Stub
  (PLAN 4.10), needed by banking.delta.12 (counterparty-refund-direction.test.ts)."""
  raise PortStub("src/lib/agent/categorize/candidates.ts:candidateFromProposal")


async def count_verifikat_missing_document(session: AsyncSession, company_id: UUID | str) -> int:
  """src/lib/worklist/categories.ts countVerifikatMissingDocument: the Att göra row's number of posted verifikat
  without underlag (verifikat_without_documents' total_count with p_limit 1); a failed read is logged and counts 0.
  Stub (PLAN 4.10), needed by purchasing.api.01 (GET /receipt-hunt/agent-handoff)."""
  raise PortStub("src/lib/worklist/categories.ts:countVerifikatMissingDocument")


def score_underlag_candidates(transaction: Mapping[str, Any], items: list[Any]) -> list[dict[str, Any]]:
  """src/lib/agent-context/underlag-candidates.ts scoreUnderlagCandidates: score unmatched inbox items against one
  transaction through the shared receipt matcher and return the strongest few, best first (pure). Each candidate
  {inbox_item_id, document_id, merchant_name, receipt_date, total_amount, vat_amount, currency, confidence,
  amountSource 'total' | 'prominent', amountAgrees, matchReasons, channelContext}. Stub (PLAN 4.10), needed by
  purchasing.api.01 (lib/receipt-hunt/select.ts, behind the receipt-hunt routes)."""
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


# src/lib/suggestions/package-switch.ts SWITCHABLE_PACKAGE_IDS: every package of lib/modules/packages.ts but Bokföring.
# A value stub (RULINGS 1, pinned by tests/tenancy/test_owner_value_stubs.py), needed by POST /packages/{package_id}
# (tenancy.api.05): agent replaces this line when it ports package-switch.ts.
SWITCHABLE_PACKAGE_IDS: tuple[str, ...] = (
  "bank",
  "customer-invoices",
  "supplier-invoices-and-payments",
  "receipts-and-documents",
  "expenses",
  "payroll",
  "assets",
  "pos-and-webshop",
)


def switch_on_refusal(capabilities: Mapping[str, Any], package_id: str) -> dict[str, str] | None:
  """src/lib/operations/packages.ts switchOnRefusal (agent.api.22), copied ahead for the Anpassa page
  (GET /settings/anpassa, tenancy.web.08): why switching a package on is refused, or None: the plan, the country or
  the legal form does not offer it. Read from the resolved capabilities, the same reasons the menu and tools/list
  decide with. agent keeps this when it ports packages.ts (stubs/tenancy.csv)."""
  pkg = next((p for p in capabilities["packages"] if p["id"] == package_id), None)
  if pkg is None:
    return {"code": "PACKAGE_NOT_SWITCHABLE", "messageSv": "Paketet finns inte."}
  if "unsupported_country" in pkg["reasons"]:
    return {"code": "PACKAGE_NOT_IN_COUNTRY", "messageSv": f"{pkg['name_sv']} finns inte för företag i det här landet."}
  not_for_form = any(m["package"] == pkg["id"] and "unsupported_legal_form" in m["reasons"] for m in capabilities["modules"])
  if not_for_form:
    return {
      "code": "PACKAGE_NOT_FOR_LEGAL_FORM",
      "messageSv": (
        "Lön är inte påslaget för den här bolagsformen. Ange under Inställningar → Bokföring → Löner att företaget betalar ut lön, och slå sedan på Lön."
        if pkg["id"] == "payroll"
        else f"{pkg['name_sv']} är inte tillgängligt för företagets bolagsform."
      ),
    }
  if "needs_plan" in pkg["reasons"]:
    return {"code": "PACKAGE_NOT_IN_PLAN", "messageSv": f"{pkg['name_sv']} ingår inte i företagets abonnemang."}
  return None


@dataclass(frozen=True, slots=True)
class OperationStub:
  """A lib/operations operation (defineOperation) another module needs before agent ports it: its id, and `run`
  raising PortStub. agent replaces each with the real operation."""

  id: str
  source: str

  async def run(self, ctx: Any, input_: Any, *, dry_run: bool) -> Any:
    raise PortStub(self.source)


# src/lib/operations/packages.ts packagesEnable / packagesDisable (agent.api.22).
PACKAGES_ENABLE = OperationStub("packages.enable", "src/lib/operations/packages.ts:packagesEnable")
PACKAGES_DISABLE = OperationStub("packages.disable", "src/lib/operations/packages.ts:packagesDisable")

# src/lib/operations/journal-entries.ts journalEntriesStrikeLines / journalEntriesCorrectMetadata (agent.api.08): the
# inline rättelse behind v1 and an approved proposal, on {journal_entry_id, ...the route's body}. Needed by
# bookkeeping.tests.07.
JOURNAL_ENTRIES_STRIKE_LINES = OperationStub("journal-entries.strike-lines", "src/lib/operations/journal-entries.ts:journalEntriesStrikeLines")
JOURNAL_ENTRIES_CORRECT_METADATA = OperationStub("journal-entries.correct-metadata", "src/lib/operations/journal-entries.ts:journalEntriesCorrectMetadata")
# journalEntriesRedate of the same file: "Flytta till annat datum" behind v1 and an approved proposal, on
# {journal_entry_id, new_entry_date}. Needed by banking.tests.06.
JOURNAL_ENTRIES_REDATE = OperationStub("journal-entries.redate", "src/lib/operations/journal-entries.ts:journalEntriesRedate")


# src/lib/operations/accrual-schedules.ts (agent.api.17): the "Ny periodisering" create fields, their period refine
# and the operation. Owner-value stubs (RULINGS ruling 1, pinned by tests/bookkeeping/test_accrual_create_route.py):
# the dashboard route POST /bookkeeping/accruals validates its body with them before agent lands. agent replaces them
# when it ports accrual-schedules.ts; ACCRUAL_SCHEDULES_CREATE.run is createManualAccrualSchedule (bookkeeping.api.14)
# with manualResult on the created row.
class CreateManualAccrualFields(ZodModel):
  direction: Literal["expense", "revenue"]
  amount_sek: Annotated[ZMoney, gt(0), lte(99999999)]
  balance_account: Annotated[AccountNumber, refine(is_interim_balance_account, "Balanskontot måste vara ett 17xx- eller 29xx-konto.")]
  target_account: Annotated[AccountNumber, refine(is_bas_result_account, "Resultatkontot måste vara ett konto i klass 3-8.")]
  period_start: SaneIsoDate
  months: Annotated[ZInt, gte(1), lte(120)] = OMIT
  period_end: SaneIsoDate = OMIT
  description: Annotated[ZString, trim(), min_len(1), max_len(500)]
  dimensions: dict[str, ZString] = OMIT
  origin_journal_entry_id: Annotated[ZString, uuid()] = OMIT


def create_names_period(value: Any) -> bool:
  """createNamesPeriod: the input gives months or period_end."""
  return getattr(value, "months", None) is not None or getattr(value, "period_end", None) is not None


CREATE_NEEDS_A_PERIOD = {"message": "Ange antal månader eller ett slutdatum.", "path": ["months"]}

ACCRUAL_SCHEDULES_CREATE = OperationStub("accrual-schedules.create", "src/lib/operations/accrual-schedules.ts:accrualSchedulesCreate")


# The same file's "Ändra periodisering" fields and "Ångra periodisering" operation, for PATCH /bookkeeping/accruals/{id}
# and POST .../cancel (bookkeeping.api.13; pinned by tests/bookkeeping/test_accrual_plan_routes.py).
# ACCRUAL_SCHEDULES_CANCEL.run is cancelManualSchedule (bookkeeping.api.14) on {accrual_schedule_id}.
class ReplanAccrualFields(ZodModel):
  period_end: SaneIsoDate = OMIT
  release_day: Annotated[ZInt, gte(1), lte(31)] | None = None


def replan_changes_something(value: Any) -> bool:
  """replanChangesSomething: the body names period_end or release_day (an explicit null release_day is a change)."""
  return bool({"period_end", "release_day"} & value.model_fields_set)


REPLAN_NEEDS_A_CHANGE = {"error": "Ange ett nytt slutdatum, en ny bokföringsdag eller båda.", "path": ["period_end"]}

ACCRUAL_SCHEDULES_CANCEL = OperationStub("accrual-schedules.cancel", "src/lib/operations/accrual-schedules.ts:accrualSchedulesCancel")


class OperationError(Exception):
  """src/lib/operations/errors.ts OperationError: a failed operation outcome as a raised value, for the doors that report
  failures by raising. The registry code rides on `code`, the outcome's own next step on `remediation`. Ported ahead with
  throw_outcome_failure by bookkeeping.api.13 (the automatic lock); agent moves both when it ports the file."""

  def __init__(self, code: str, *, details: Any = None, message_sv: str | None = None, remediation: Any = None) -> None:
    entry = get_error_entry(code)
    super().__init__(message_sv if message_sv is not None else entry.message_sv if entry is not None else code)
    self.code = code
    self.details = details
    if remediation:
      self.remediation = remediation


def throw_outcome_failure(outcome: Any) -> NoReturn:
  """src/lib/operations/errors.ts throwOutcomeFailure: raise the failure of an outcome; a wrapped error is re-raised as is."""
  if outcome.error:
    raise outcome.error
  raise OperationError(outcome.code, details=outcome.details, message_sv=outcome.message_sv, remediation=getattr(outcome, "remediation", None))


async def stage_operation(op: Any, ctx: Any, input_: Any, actor: Mapping[str, Any], *, dry_run: bool) -> Any:
  """src/lib/operations/stage.ts stageOperation (agent.api.23): the operation's dry run, then a pending_operations row
  for an approver. Answers {ok: false, outcome} | {ok: true, dryRun: true, plan} | {ok: true, dryRun: false, plan, row}."""
  raise PortStub("src/lib/operations/stage.ts:stageOperation")


async def staged_filed_vat_note(
  session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any], *, user_id: UUID | str, log: Any
) -> dict[str, Any] | None:
  """src/lib/pending-operations/filed-vat-note.ts stagedFiledVatNote: the Swedish note on a staged proposal
  ({operation_type, params, preview_data}) that would change a filed momsdeklaration, {text, periods}, or None; a check
  that cannot be made is no note. Stub (PLAN 4.10) for vat.api.01 (filed-period-chain.test.ts)."""
  raise PortStub("src/lib/pending-operations/filed-vat-note.ts:stagedFiledVatNote")


async def propose_bank_matches_for_arrived_rows(session: AsyncSession, company_id: str, transactions: list[dict[str, Any]]) -> None:
  """proposeBankMatchesForArrivedRows: offer arrived bank rows to the open inbox items they could pay, as proposals
  (api.agent.inbox_bank_match)."""
  from api.agent.inbox_bank_match import propose_bank_matches_for_arrived_rows as propose

  await propose(session, company_id, transactions)


async def propose_bank_match_for_inbox_item(session: AsyncSession, company_id: UUID | str, inbox_item_id: UUID | str, log: Any = None) -> None:
  """proposeBankMatchForInboxItem: match on arrival's look in the bank for one inbox item, never raising
  (api.agent.inbox_bank_match)."""
  from api.agent.inbox_bank_match import propose_bank_match_for_inbox_item as propose

  await propose(session, company_id, inbox_item_id, log)


async def check_never_checked_inbox_items(session: AsyncSession, company_id: UUID | str, item_ids: Sequence[str], log: Any = None) -> list[str]:
  """checkNeverCheckedInboxItems: the same look for items never checked under the rules in force, claimed first; answers
  the ids it checked, never raising (api.agent.inbox_bank_match)."""
  from api.agent.inbox_bank_match import check_never_checked_inbox_items as check

  return await check(session, company_id, item_ids, log)


async def list_removed_inbox_items(ctx: Any) -> dict[str, Any]:
  """src/lib/operations/inbox-restore.ts listRemovedInboxItems (ctx = OperationContext {session, company_id, user_id,
  log}): Senast borttagna, the inbox items whose deletion kept a copy on its suggestion_log decision. Answers the
  OperationOutcome `{ok, data: {removed_items}}`. Stub (PLAN 4.10), needed by platform.tests.12."""
  raise PortStub("src/lib/operations/inbox-restore.ts:listRemovedInboxItems")


async def restore_inbox_item(ctx: Any, inbox_item_id: UUID | str, *, dry_run: bool = False) -> dict[str, Any]:
  """src/lib/operations/inbox-restore.ts restoreInboxItem: put a deleted inbox item back under its own id from the
  copy its deletion kept. Answers `{ok, data: {id, document_id, restored}}` or `{ok: false, code, details?}`
  (INBOX_ITEM_RESTORE_IN_INBOX, INBOX_ITEM_RESTORE_BOOKED, INBOX_ITEM_RESTORE_NOT_FOUND). Stub (PLAN 4.10), needed by
  platform.tests.12."""
  raise PortStub("src/lib/operations/inbox-restore.ts:restoreInboxItem")


async def follow_receipts_of_supplier_invoice(session: AsyncSession, company_id: str, user_id: str, supplier_invoice_id: str) -> list[dict[str, Any]]:
  """src/lib/operations/inbox-companion.ts followReceiptsOfSupplierInvoice (ctx = {supabase, companyId, userId, log}):
  move each receipt kept as the settled supplier invoice's companion onto the payment's verifikat. Answers the
  PairedReceiptFollow list (`{status, code?, ...}` each). Stub (PLAN 4.10), needed by events.api.03 (the
  inbox-receipt-follow consumer of supplier_invoice.match_confirmed)."""
  raise PortStub("src/lib/operations/inbox-companion.ts:followReceiptsOfSupplierInvoice")


async def insert_staged_operation(session: AsyncSession, input_: Mapping[str, Any], log: Any = None) -> dict[str, Any]:
  """src/lib/pending-operations/stage.ts insertStagedOperation: a pending_operations row outside MCP's staging path.
  `input_` is the TS's StagedOperationInsert in snake_case (company_id, user_id, operation_type, title, params,
  preview_data, actor: {type, id?, label?}, date_for_period_check?, compliance_note?, agent_reason?); answers
  `{row, periodStatus?}`. Stub (PLAN 4.10), needed by bookkeeping.api.13 (booking_review_stage)."""
  raise PortStub("src/lib/pending-operations/stage.ts:insertStagedOperation")


async def staged_booking_review(session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any]) -> Any:
  """src/lib/pending-operations/staged-booking-review.ts stagedBookingReview: the block a staged supplier invoice from the
  Inkorg matches, any other operation through api.bookkeeping.booking_review_operation_gate.operation_booking_review;
  answers its OperationBookingReview or None. Stub (PLAN 4.10), needed by bookkeeping.api.13
  (test_booking_review_supplier_invoices.py)."""
  raise PortStub("src/lib/pending-operations/staged-booking-review.ts:stagedBookingReview")


async def apply_company_grant(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/grants/enforce.ts applyCompanyGrant: whether a company grant approves the key's staged operation. `input_` is
  `{company_id, user_id, operation_id, credential: {actor_type, api_key_id, unattended_commit_limit}, user_email?, log}`;
  answers `{applied: true, ...}` or `{applied: false, reason}`. Stub (PLAN 4.10), needed by bookkeeping.api.13
  (test_booking_review_approval_gate.py)."""
  raise PortStub("src/lib/grants/enforce.ts:applyCompanyGrant")


async def commit_pending_operation(
  session: AsyncSession,
  user_id: UUID | str,
  company_id: UUID | str,
  operation: Mapping[str, Any],
  *,
  commit_method: str,
  actor: Mapping[str, Any],
  user_email: str | None = None,
  keep_fixable_refusals: bool = False,
  acknowledged_warnings: Sequence[str] | None = None,
  duplicate_review: Mapping[str, str] | None = None,
  attest_decisions: Any = None,
) -> dict[str, Any]:
  """src/lib/pending-operations/commit.ts commitPendingOperation: the executor every approval door ends in. Answers the TS's
  CommitResult: `{status: 'committed' | 'rejected' | 'failed', data?, error?, http_status?, auto_rejected?, code?,
  account_numbers?, operation_status?}`. `keep_fixable_refusals` hands an operation the person can fix back to 'pending';
  `duplicate_review` (`{}`, or `{expected_journal_entry_id}` for a reviewed duplicate) does so for a possible duplicate;
  `attest_decisions` is a bulk approval's AttestDecisionBatch, flushed by the caller. Stub (PLAN 4.10), needed by
  platform.tests.07 (grants exit check) and agent.api.01 (the approval routes)."""
  raise PortStub("src/lib/pending-operations/commit.ts:commitPendingOperation")


async def run_scheduled_suggestions(session: AsyncSession, log: Any) -> dict[str, Any]:
  """src/lib/suggestions/sweep.ts runScheduledSuggestions: the detectors that run on a schedule stage their proposals, across
  companies. Answers `{ran, companies, staged, skipped_full, stopped_early}`. Stub (PLAN 4.10), needed by agent.api.01 (the
  actor operations.expire_pending; agent.api.27)."""
  raise PortStub("src/lib/suggestions/sweep.ts:runScheduledSuggestions")


async def list_open_suggestions(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """src/lib/suggestions/list.ts listOpenSuggestions: the company's open suggestions (detector, operation_type,
  title, reason, pending_operation_id). Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/suggestions/list.ts:listOpenSuggestions")


async def run_event_detectors(session: AsyncSession, event: Mapping[str, Any]) -> None:
  """src/lib/suggestions/handler.ts runEventDetectors: run the suggestion detectors subscribed to a bus event
  (`{type, payload}`). Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/suggestions/handler.ts:runEventDetectors")


async def load_grant_review(session: AsyncSession, company_id: UUID | str, *, with_agents: bool = False) -> dict[str, Any]:
  """src/lib/grants/review.ts loadGrantReview: the "Bokfört enligt regel" review (paused, has_active_grants,
  postings); `with_agents` adds the agent that booked each posting. Stub (PLAN 4.10), needed by platform.tests.07 (grants
  exit check)."""
  raise PortStub("src/lib/grants/review.ts:loadGrantReview")


async def stage_grant_revocation(session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, user_label: str, grant_id: str) -> dict[str, Any]:
  """src/lib/grants/actions.ts stageGrantRevocation: stage a revoke_grant pending operation (`{ok, operationId}`).
  Stub (PLAN 4.10), needed by platform.tests.07 (grants exit check)."""
  raise PortStub("src/lib/grants/actions.ts:stageGrantRevocation")


async def find_underlag_candidates(session: AsyncSession, company_id: UUID | str, transaction: Mapping[str, Any]) -> list[dict[str, Any]]:
  """src/lib/agent-context/underlag-candidates.ts findUnderlagCandidates: the open inbox items whose document can
  still go on a verifikat for the bank row (`{id, date, description, merchant_name, amount, currency}`), each with
  its inbox_item_id. Stub (PLAN 4.10), needed by platform.tests.08 (inbox item open doors)."""
  raise PortStub("src/lib/agent-context/underlag-candidates.ts:findUnderlagCandidates")


async def book_inbox_item_directly(ctx: Any, inbox_item_id: str, body: Mapping[str, Any], *, request_id: str | None) -> dict[str, Any]:
  """src/lib/operations/inbox-book-direct.ts bookInboxItemDirectly (ctx = OperationContext {session, company_id, user_id,
  log}; `request_id` is the TS's ctx.requestId, which its error envelopes carry): the rules of POST
  /items/{id}/book-direct and of the Inkorg's one click, on a BookInboxItemDirectlySchema body. Answers `{ok: true,
  journal_entry, transaction_id}` or `{ok: false, response}` (the refusal already rendered). Stub (PLAN 4.10), needed by
  documents.tests.02 (the booking doors' underlag)."""
  raise PortStub("src/lib/operations/inbox-book-direct.ts:bookInboxItemDirectly")


async def book_inkorg_item(ctx: Any, inbox_item_id: str, body: Any, *, request_id: str) -> dict[str, Any]:
  """src/lib/operations/inkorg-book.ts bookInkorgItem (ctx = OperationContext {session, company_id, user_id, log} with
  request_id), behind POST /api/inkorg/items/{id}/book: book the item by the plan its preview token pins (one
  verifikat against the bank row, or register the invoice, or register and settle it). Answers `{ok: true, data}` or
  `{ok: false, response}` (the refusal already rendered). Stub (PLAN 4.10), needed by documents.api.04."""
  raise PortStub("src/lib/operations/inkorg-book.ts:bookInkorgItem")


async def read_inkorg_booking_plan(ctx: Any, inbox_item_id: str, query: Any) -> dict[str, Any]:
  """src/lib/operations/inkorg-book.ts readInkorgBookingPlan, behind GET /api/inkorg/items/{id}/booking-plan: the
  one-click plan for the item and the preview token that pins it. Answers the OperationOutcome (`{ok, data}`,
  `{ok, dryRun, preview}` or a failure for session_failure_response). Stub (PLAN 4.10), needed by documents.api.04."""
  raise PortStub("src/lib/operations/inkorg-book.ts:readInkorgBookingPlan")


async def register_and_settle_inbox_item(ctx: Any, inbox_item_id: str, body: Any, *, request_id: str) -> dict[str, Any]:
  """src/lib/operations/inbox-register-and-settle.ts registerAndSettleInboxItem, behind POST
  /api/inkorg/items/{id}/register-and-settle: register the item as a supplier invoice and book its payment on the
  bank row. Answers `{ok: true, data, warnings}` or `{ok: false, response}`. Stub (PLAN 4.10), needed by
  documents.api.04."""
  raise PortStub("src/lib/operations/inbox-register-and-settle.ts:registerAndSettleInboxItem")


async def follow_invoice_with_receipt(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, invoice_item_id: str, receipt_item_id: str
) -> dict[str, Any]:
  """src/lib/operations/inbox-companion.ts followInvoiceWithReceipt, behind POST /api/inkorg/items/{id}/companion:
  the receipt follows its booked invoice onto the same verifikat. Answers the operation outcome (`{ok: true, data:
  {status: completed | waiting | already_done, ...}}` or a refusal). Stub (PLAN 4.10), needed by platform.tests.08
  (inbox item open doors)."""
  raise PortStub("src/lib/operations/inbox-companion.ts:followInvoiceWithReceipt")


async def count_inbox_documents(session: AsyncSession, company_id: UUID | str) -> int:
  """src/lib/worklist/categories.ts countInboxDocuments: the documents waiting in the Att göra inbox row (open
  invoice_inbox_items with a document, counted per document). Stub (PLAN 4.10) for tenancy.api.06 (the
  unhandled_documents obligation of api.companies.modules.obligations)."""
  raise PortStub("src/lib/worklist/categories.ts:countInboxDocuments")


# Company grants (migrations 20261017100000-100500): the RPCs src/lib/grants/* and the pending-operations commit call
# (agent.api.12/15/17). Stubs (PLAN 4.10) for tenancy.tests.02 (tests/integrity/test_pg_company_grants.py). Each answers
# the RPC's jsonb result as a dict; the RPCs that read auth.uid() read the session's user (app.user_id).


async def create_company_grant(
  session: AsyncSession,
  company_id: UUID,
  decided_by: UUID,
  actor_type: str | None,
  actor_label: str | None,
  pending_operation_id: UUID | None,
  operation_type: str,
  counterparty_key: str,
  counterparty_label: str,
  direction: str,
  category: str,
  vat_treatment: str | None,
  reverse_charge_kind: str | None,
  account_number: str,
  line_accounts: Sequence[str],
  amount_limit_sek: Any,
  monthly_limit_sek: Any,
  credential_scope: str,
  credential_id: UUID | None,
  evidence: Mapping[str, Any],
  supplier_id: UUID | None = None,
  item_lines: Sequence[str] | None = None,
) -> dict[str, Any]:
  """The `create_company_grant(...)` RPC: a new grant version for the counterparty (superseding the live one), with
  its audit rows; `{ok: true, grant_id, version, superseded_grant_id}` or `{ok: false, code[, field]}`."""
  raise PortStub("function:create_company_grant")


async def revoke_company_grant(
  session: AsyncSession,
  company_id: UUID,
  grant_id: UUID,
  decided_by: UUID,
  actor_type: str | None = None,
  actor_label: str | None = None,
  pending_operation_id: UUID | None = None,
) -> dict[str, Any]:
  """The `revoke_company_grant(...)` RPC: `{ok, unchanged, revoked_reason, postings_count, postings}`."""
  raise PortStub("function:revoke_company_grant")


async def claim_company_grant(session: AsyncSession, pending_operation_id: UUID, api_key_id: UUID) -> dict[str, Any]:
  """The `claim_company_grant(p_pending_operation_id, p_api_key_id)` RPC: the claim gate. `{matched: true, use_id,
  company_id, grant_id, grant_version, amount_sek}` or `{matched: false, reason}`."""
  raise PortStub("function:claim_company_grant")


async def complete_company_grant_use(session: AsyncSession, use_id: UUID, journal_entry_id: UUID) -> dict[str, Any]:
  """The `complete_company_grant_use(p_use_id, p_journal_entry_id)` RPC: `{ok, unchanged, pattern_verified}`."""
  raise PortStub("function:complete_company_grant_use")


async def release_company_grant_use(session: AsyncSession, use_id: UUID, reason: str) -> dict[str, Any]:
  """The `release_company_grant_use(p_use_id, p_reason)` RPC."""
  raise PortStub("function:release_company_grant_use")


async def list_company_grant_postings(session: AsyncSession, company_id: UUID, only_unreviewed: bool = True, limit: int = 50) -> list[dict[str, Any]]:
  """The `list_company_grant_postings(p_company_id, p_only_unreviewed, p_limit)` RPC: the caller's company's postings
  a grant let through (none for a non-member)."""
  raise PortStub("function:list_company_grant_postings")


async def mark_company_grant_uses_reviewed(session: AsyncSession, company_id: UUID, use_ids: Sequence[UUID]) -> dict[str, Any]:
  """The `mark_company_grant_uses_reviewed(p_company_id, p_use_ids)` RPC: `{ok: true, reviewed}` or `{ok: false,
  code: 'GRANT_REVIEW_FORBIDDEN'}`."""
  raise PortStub("function:mark_company_grant_uses_reviewed")


async def set_company_grants_paused(session: AsyncSession, company_id: UUID, paused: bool) -> dict[str, Any]:
  """The `set_company_grants_paused(p_company_id, p_paused)` RPC, the kill switch: `{ok, unchanged, paused}` or
  `{ok: false, code: 'GRANT_ADMIN_REQUIRED'}`."""
  raise PortStub("function:set_company_grants_paused")


async def company_grant_candidate(session: AsyncSession, company_id: UUID, transaction_id: UUID, min_count: int = 5, window_months: int = 12) -> dict[str, Any]:
  """The `company_grant_candidate(...)` RPC, the grant-candidate detector's input."""
  raise PortStub("function:company_grant_candidate")


def grant_counterparty_key(merchant_name: str | None, original_description: str | None, description: str | None) -> str:
  """The SQL `grant_counterparty_key(...)` helper the grant RPCs carry: the counterparty identity of a bank line."""
  raise PortStub("function:grant_counterparty_key")


# Package choices (migration 20261016200400): the RPCs src/lib/operations/packages.ts and src/lib/suggestions/* call
# (agent.api.22/26/27). Stubs (PLAN 4.10) for tenancy.tests.02 (tests/integrity/test_pg_company_package_choices.py).


async def set_company_package_choice(
  session: AsyncSession,
  company_id: UUID,
  package_id: str,
  enabled: bool,
  source: str,
  decided_by: UUID,
  actor_type: str | None = None,
  actor_label: str | None = None,
  pending_operation_id: UUID | None = None,
) -> dict[str, Any]:
  """The `set_company_package_choice(...)` RPC: writes the company_capability_config row `package:<id>` and its audit
  row; `{ok, unchanged, enabled, previous_enabled, capability_config_id}` or `{ok: false, code}`."""
  raise PortStub("function:set_company_package_choice")


async def package_usage(session: AsyncSession, company_id: UUID, since: Any) -> list[dict[str, Any]]:
  """The `package_usage(p_company_id, p_since)` RPC: `{package_id, used_since, open_obligations}` per switchable
  package."""
  raise PortStub("function:package_usage")


async def package_open_obligations(session: AsyncSession, company_id: UUID, package_id: str) -> list[str]:
  """The SQL `package_open_obligations(...)` helper package_usage carries: the open work that names the package."""
  raise PortStub("function:package_open_obligations")


def passed(id: str, detail: str | None = None) -> dict[str, Any]:  # noqa: A002 - the TS parameter name
  """src/lib/suggestion-log/checks.ts passed: a guard the door ran, which passed. A value stub with its TS body
  (RULINGS ruling 1), needed by documents.delta.01 (deleteInboxItem's decision row); agent.api.26 replaces it."""
  return {"id": id, "result": "pass", "detail": detail}


def warned(id: str, detail: str) -> dict[str, Any]:  # noqa: A002 - the TS parameter name
  """src/lib/suggestion-log/checks.ts warned: a guard the door ran, which let the booking through with a warning. A value
  stub with its TS body (RULINGS ruling 1), needed by purchasing.delta.11 (create_supplier_invoice); agent.api.26
  replaces it."""
  return {"id": id, "result": "warn", "detail": detail}


def result_accounts(accounts: Sequence[str | None]) -> list[str]:
  """src/lib/suggestion-log/inbox-classify.ts resultAccounts: the result accounts (3xxx-8xxx) a booking used, each once
  and sorted. A value stub with its TS body (RULINGS ruling 1), needed by purchasing.delta.11; agent.api.26 replaces it."""
  return sorted({a for a in accounts if a and re.fullmatch(r"[3-8][0-9]{3}", a)})


async def reject_superseded_inbox_conversions(session: AsyncSession, company_id: Any, inbox_item_id: Any, supplier_invoice_id: str) -> int:
  """src/lib/pending-operations/supersede.ts rejectSupersededInboxConversions: the staged conversions of an inbox item that
  was registered another way stop looking approvable. Behaving PortStub (PLAN 4.10), needed by purchasing.delta.11: rejects
  none, the TS's answer when they cannot be rejected (it never throws); agent.api.24 ports it."""
  return 0


def duplicate_check(verdict: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/suggestion-log/checks.ts duplicateCheck: the booking-time duplicate guard's outcome (DuplicateVerdict) as a
  check; a bypassed candidate is a warning that names it. A value stub with its TS body (RULINGS ruling 1), needed by
  banking.delta.16; agent.api.26 replaces it."""
  kind = verdict["kind"]
  if kind == "clear":
    return passed("duplicate")
  if kind == "allowed_none":
    # allow_duplicate was set, but no candidate was found: nothing was bypassed.
    return passed("duplicate", "allow_duplicate")
  if kind == "detection_failed":
    return {"id": "duplicate", "result": "warn", "detail": "detection_failed"}
  if verdict["journal_entry_id"]:
    candidate = f"journal_entry:{verdict['journal_entry_id']}"
  elif verdict["transaction_id"]:
    candidate = f"transaction:{verdict['transaction_id']}"
  else:
    candidate = "unknown"
  return {"id": "duplicate", "result": "warn", "detail": f"{'force' if kind == 'forced' else 'allow_duplicate'}:{candidate}"}


async def snapshot_inbox_extraction(session: AsyncSession, company_id: Any, item: Mapping[str, Any]) -> dict[str, Any]:
  """src/lib/suggestion-log/inbox.ts snapshotInboxExtraction: what the model read of an inbox item's underlag, taken
  before the item changes. Behaving PortStub (PLAN 4.10), needed by documents.delta.01 (deleteInboxItem): answers the
  TS's starting snapshot, without the document's model reading or the read's inputs; agent.api.26 ports the rest."""
  return {
    "companyId": company_id,
    "inboxItemId": item["id"],
    "documentId": item.get("document_id"),
    "extraction": item.get("extracted_data"),
    "model": None,
  }


async def record_inbox_decision(
  session: AsyncSession,
  snapshot: Mapping[str, Any],
  booking: Mapping[str, Any] | None,
  user_id: Any,
  checks: Sequence[Mapping[str, Any]] | None = None,
  removed_item: Mapping[str, Any] | None = None,
) -> None:
  """src/lib/suggestion-log/inbox.ts recordInboxDecision: the suggestion_log row of a decision on an inbox item (a
  deletion keeps the item's row as it was, so it can be put back). Behaving PortStub (PLAN 4.10), needed by
  documents.delta.01 (deleteInboxItem): records nothing and never raises, as the TS never throws; agent.api.26 ports
  it."""


async def load_entry_lines(session: AsyncSession, company_id: Any, journal_entry_id: Any) -> list[dict[str, Any]]:
  """src/lib/suggestion-log/inbox.ts loadEntryLines: the posted lines ({account, debit, credit}) of a verifikat, for doors
  that do not have them at hand; [] when they cannot be read. Its TS body, needed by banking.delta.17 (the bulk inbox
  booking); agent.api.26 replaces it."""
  if not journal_entry_id:
    return []
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("""
            SELECT l.account_number, l.debit_amount, l.credit_amount
              FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
             WHERE e.id = CAST(:id AS uuid) AND e.company_id = :c
          """),
          {"id": str(journal_entry_id), "c": company_id},
        )
      ).all()
  except DBAPIError as err:
    log.warning("could not read the booked lines for the decision", companyId=str(company_id), journalEntryId=str(journal_entry_id), error=str(err))
    return []
  return [{"account": account, "debit": to_double(debit or 0), "credit": to_double(credit or 0)} for account, debit, credit in rows]


def booked_totals(lines: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  """src/lib/suggestion-log/inbox-classify.ts bookedTotals: the total and VAT a verifikat books, for doors that post
  lines rather than an invoice: the larger side once VAT is set aside, and the net of the 26xx lines (a reverse charge's
  self-assessed pair counts for neither). Its TS body, needed by banking.delta.17; agent.api.26 replaces it."""
  debit = credit = vat = 0.0
  for line in lines:
    if line["account"].startswith("26"):
      vat = vat + line["debit"] - line["credit"]
    else:
      debit += line["debit"]
      credit += line["credit"]
  return {"total": round_ore_double(max(debit, credit)), "vat_amount": round_ore_double(abs(vat))}


async def refuse_when_pair_booked(session: AsyncSession, company_id: Any, item_id: Any) -> dict[str, Any] | None:
  """src/lib/operations/inbox-pair-guard.ts refuseWhenPairBooked: the refusal ({ok: False, code, details, message_sv,
  message_en}) when the other half of an inbox item's purchase, the invoice or the receipt it came with, is booked
  already. Behaving PortStub (PLAN 4.10), needed by banking.delta.17 (the bulk inbox booking): refuses nothing, the TS's
  answer when the pairing cannot be read; agent.api.20 ports it."""
  return None


async def get_booking_why_data(session: AsyncSession, company_id: UUID, journal_entry_id: str, *, log: Any) -> dict[str, Any] | None:
  """src/lib/suggestion-log/receipt-display-data.ts getBookingWhyData: what "Därför bokades den så" renders for one
  verifikat (its commit actor, its decisions, the people the view names), or None when the company has no such verifikat.
  Accounted's profilesClient (the service client past `profiles` RLS) has no counterpart: the port reads the names itself.
  Stub (PLAN 4.10), needed by bookkeeping.api.13."""
  raise PortStub("src/lib/suggestion-log/receipt-display-data.ts:getBookingWhyData")


def cost_account_for(category: PurchaseCategoryCode, counterparty_account: str | None, supplier_default_account: str | None) -> str | None:
  """src/lib/operations/inkorg-one-click.ts costAccountFor: the cost account of the category, the counterparty's booked
  account when the category lists it, else the supplier's default account when it does, else the category's usual account;
  None for a category with no account in the chart. Behaving stub, the TS body (PLAN 4.10), needed by purchasing.delta.06
  (invoice_words_account); agent.api.21 ports the file."""
  for account in (counterparty_account, supplier_default_account):
    if account and category in SE_PURCHASE_CATEGORY_PACK.categories_for(account):
      return account
  accounts = SE_PURCHASE_CATEGORY_PACK.accounts_for(category)
  return accounts[0] if accounts else None


async def list_skattekonto_payment_due(session: AsyncSession, company_id: UUID | str, today: str) -> dict[str, Any] | None:
  """src/lib/worklist/categories.ts listSkattekontoPaymentDue: the next skattekonto charge on or after `today` that the synced saldo does
  not cover, less the bank payments already on their way: SkattekontoPaymentDue {due, charge, balance (None without a snapshot), amount
  (always above 0), count, ocr (None when no reference can be derived), bankgiro}, or None when nothing is to be paid in. Never raises: a
  failed read is logged and answers None. Stub (PLAN 4.10) for banking.api.15 (preparing a skattekonto payment)."""
  raise PortStub("src/lib/worklist/categories.ts:listSkattekontoPaymentDue")


REVIEW_RECENT_DAYS = 60


def review_since(now: datetime | None = None) -> str:
  """src/lib/worklist/categories.ts reviewSince: how far back "say what this is" reaches, as an ISO timestamp. The read backfill
  types years of history, and asking about every old document it could not name would bury Att göra. Ported ahead by arkiv.api.01
  (GET /arkiv/review); agent keeps it beside countUnclassifiedDocuments."""
  return ((now or datetime.now(UTC)) - timedelta(days=REVIEW_RECENT_DAYS)).isoformat()
