"""The unexplained queue: differences that should be zero, run on demand, each with what it compares, where a person sees
the same figures, and the call that names the items behind it (port of src/lib/unexplained/registry.ts).

The answers the doors serve (lib/operations/unexplained.ts):
  - list_unexplained(): every check run for the company, one row per subject, the unexplained ones first, then the ones
    that could not be checked (with the reason), then the ones that are ok;
  - get_unexplained_check(): one check with its definition, basis, the figures it compares and every subject's result
    with both figures;
  - explain_unexplained(): one subject's difference broken into parts and the items behind them (typed handles), paged.

A check never raises past this file: a failed read is a cannot_check with SOURCE_FAILED (retryable when transient). The
doors refuse only what the caller sent wrong (an unknown check, a subject that does not exist).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import urlencode
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.js_json import js_string
from api.reconciliation.unexplained.checks.bank_balance import BANK_BALANCE_VS_BANK
from api.reconciliation.unexplained.checks.reskontra import PAYABLES_VS_LEDGER, RECEIVABLES_VS_LEDGER
from api.reconciliation.unexplained.checks.skattekonto import SKATTEKONTO_VS_SKATTEVERKET
from api.reconciliation.unexplained.checks.unbooked_bank import UNBOOKED_BANK_LINES_OVERDUE
from api.reconciliation.unexplained.checks.vat_settlement import VAT_DECLARED_NOT_SETTLED
from api.reconciliation.unexplained.shared import cannot_check, source_failed
from api.reconciliation.unexplained.types import (
  CHECK_IDS,
  SUBJECT_PARAM_KEYS,
  AnyCheckDefinition,
  CheckBreakdown,
  CheckContext,
  CheckId,
  CheckItem,
  CheckNextAction,
  CheckPart,
  CheckRefusal,
  CheckRefusalCode,
  CheckRun,
  CheckSide,
  CheckSource,
  CheckStatus,
  CheckSubject,
  CheckSubjectParams,
  UnexplainedErrorCode,
)
from api.reports.measures.explain import page_of

# Every check, in the order the queue lists them within a status.
CHECK_DEFINITIONS: tuple[AnyCheckDefinition, ...] = (
  RECEIVABLES_VS_LEDGER,
  PAYABLES_VS_LEDGER,
  BANK_BALANCE_VS_BANK,
  SKATTEKONTO_VS_SKATTEVERKET,
  VAT_DECLARED_NOT_SETTLED,
  UNBOOKED_BANK_LINES_OVERDUE,
)

_BY_ID: dict[str, AnyCheckDefinition] = {c.id: c for c in CHECK_DEFINITIONS}

REGISTERED_CHECK_IDS: tuple[CheckId, ...] = tuple(c.id for c in CHECK_DEFINITIONS)

# Default and largest page of an item list. Small: an agent reads the first page and acts.
DEFAULT_ITEM_LIMIT = 25
MAX_ITEM_LIMIT = 200

# Rows the list answers before it stops and says how many it left out.
MAX_LIST_ROWS = 30

# Rows the briefing names.
BRIEFING_TOP = 3


def get_check_definition(check_id: CheckId) -> AnyCheckDefinition:
  return _BY_ID[check_id]


@dataclass(frozen=True, slots=True)
class UnexplainedAnswer[T]:
  """UnexplainedOutcome's `{ ok: true, data }`."""

  data: T
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class UnexplainedRefusal:
  """UnexplainedOutcome's `{ ok: false, code, messageSv, details }`: what the caller sent wrong."""

  code: UnexplainedErrorCode
  message_sv: str
  details: dict[str, Any]
  ok: Literal[False] = False


type UnexplainedOutcome[T] = UnexplainedAnswer[T] | UnexplainedRefusal


class UnexplainedExplainHandle(TypedDict):
  """The call that explains one result."""

  tool: Literal["gnubok_explain_unexplained"]
  # {check_id} and the subject's parameters.
  arguments: dict[str, Any]
  v1_path: str


class UnexplainedNext(TypedDict):
  tool: str
  arguments: NotRequired[dict[str, Any]]
  screen: str


class UnexplainedRow(TypedDict):
  """One row of the queue. `subject` is in compact form: a VAT period without its dates."""

  check_id: CheckId
  name_sv: str
  status: CheckStatus
  subject: CheckSubject
  difference: Decimal | None
  unit: Literal["SEK", "count"]
  as_of: str
  summary_sv: str
  # cannot_check only: the typed reason (message in summary_sv).
  refusal_code: CheckRefusalCode | None
  # unexplained only: the tool or screen that fixes it.
  next: UnexplainedNext | None
  explain: UnexplainedExplainHandle


class UnexplainedList(TypedDict):
  as_of: str
  counts: dict[CheckStatus, int]
  # Unexplained first (largest SEK difference first), then cannot_check, then ok.
  items: list[UnexplainedRow]
  # Rows left out past MAX_LIST_ROWS (the ok rows go first).
  truncated: int


class UnexplainedResult(TypedDict):
  status: CheckStatus
  subject: CheckSubject
  difference: Decimal | None
  as_of: str
  summary_sv: str
  sides: list[CheckSide]
  refusal: CheckRefusal | None
  facts: dict[str, Any] | None
  next_action: CheckNextAction | None
  explain: UnexplainedExplainHandle


class UnexplainedCheck(TypedDict):
  check_id: CheckId
  name_sv: str
  name_en: str
  definition: str
  definition_sv: str
  basis: str
  unit: Literal["SEK", "count"]
  tolerance: Decimal
  subject_kind: Literal["company", "bank_account", "vat_period"]
  compares: list[CheckSource]
  next_action: CheckNextAction
  status: CheckStatus
  results: list[UnexplainedResult]


class UnexplainedItems(TypedDict):
  list: list[CheckItem]
  total: int
  offset: int
  next_offset: int | None


class UnexplainedExplanation(TypedDict):
  check_id: CheckId
  name_sv: str
  status: CheckStatus
  subject: CheckSubject
  difference: Decimal | None
  unit: Literal["SEK", "count"]
  as_of: str
  summary_sv: str
  sides: list[CheckSide]
  refusal: CheckRefusal | None
  parts: list[CheckPart]
  residual: Decimal | None
  reconciles: bool
  note: str | None
  items: UnexplainedItems
  next_action: CheckNextAction | None


class UnexplainedBriefingRow(TypedDict):
  check_id: CheckId
  name_sv: str
  subject: NotRequired[str]
  difference: Decimal | None
  unit: Literal["SEK", "count"]


class UnexplainedBriefing(TypedDict):
  """The agent briefing's block: counts and the top rows, never the full list."""

  tool: Literal["gnubok_list_unexplained"]
  as_of: str
  unexplained: int
  cannot_check: int
  top: list[UnexplainedBriefingRow]


def _context_of(session: AsyncSession, company_id: UUID | str, today: str | None) -> CheckContext:
  return CheckContext(session, str(company_id), today or today_iso_stockholm())


async def _safe_run(ctx: CheckContext, check: AnyCheckDefinition) -> list[CheckRun[Any]]:
  """safeRun: a check run, never raised: a failure past the check's own guards is a cannot_check."""
  try:
    async with ctx.session.begin_nested():
      return await check.run(ctx)
  except Exception as err:
    return [cannot_check({"kind": "company"}, ctx.today, source_failed(check.id, check.name_sv, err))]


def _subject_params(subject: CheckSubject) -> CheckSubjectParams:
  if subject["kind"] == "bank_account":
    return {"cash_account_id": subject["cash_account_id"]}
  if subject["kind"] == "vat_period":
    return {"period_type": subject["period_type"], "year": subject["year"], "period": subject["period"]}
  return {}


def _explain_handle(company_id: str, check: AnyCheckDefinition, subject: CheckSubject) -> UnexplainedExplainHandle:
  params = _subject_params(subject)
  query = urlencode(params)
  return {
    "tool": "gnubok_explain_unexplained",
    "arguments": {"check_id": check.id, **params},
    "v1_path": f"/api/v1/companies/{company_id}/unexplained/{check.id}/explain{f'?{query}' if query else ''}",
  }


def _next_action_for(check: AnyCheckDefinition, subject: CheckSubject) -> CheckNextAction:
  """nextActionFor: the fix for one subject, the definition's action with the subject's arguments."""
  params = _subject_params(subject)
  if not params:
    return check.next_action
  return {**check.next_action, "arguments": {**check.next_action.get("arguments", {}), **params}}


def _compact_subject(subject: CheckSubject) -> CheckSubject:
  if subject["kind"] == "vat_period":
    return {
      "kind": "vat_period",
      "period_type": subject["period_type"],
      "year": subject["year"],
      "period": subject["period"],
      "label": subject["label"],
    }
  return subject


_STATUS_ORDER: dict[CheckStatus, int] = {"unexplained": 0, "cannot_check": 1, "ok": 2}
_CHECK_ORDER: dict[str, int] = {check_id: i for i, check_id in enumerate(REGISTERED_CHECK_IDS)}


def _row_of(company_id: str, check: AnyCheckDefinition, run: CheckRun[Any]) -> UnexplainedRow:
  following: UnexplainedNext | None = None
  if run["status"] == "unexplained":
    action = _next_action_for(check, run["subject"])
    following = {"tool": action["tool"], "screen": action["screen"]}
    if "arguments" in action:
      following["arguments"] = action["arguments"]
  return {
    "check_id": check.id,
    "name_sv": check.name_sv,
    "status": run["status"],
    "subject": _compact_subject(run["subject"]),
    "difference": run["difference"],
    "unit": check.unit,
    "as_of": run["as_of"],
    "summary_sv": run["summary_sv"],
    "refusal_code": run["refusal"]["code"] if run["refusal"] else None,
    "next": following,
    "explain": _explain_handle(company_id, check, run["subject"]),
  }


def _row_order(row: UnexplainedRow) -> tuple[int, bool, Decimal, int]:
  """orderRows' comparison: within unexplained, the largest money difference first; counts after money."""
  unexplained = row["status"] == "unexplained"
  counted = unexplained and row["unit"] == "count"
  size = abs(row["difference"] or Decimal(0)) if unexplained and not counted else Decimal(0)
  return _STATUS_ORDER[row["status"]], counted, -size, _CHECK_ORDER[row["check_id"]]


async def list_unexplained(
  session: AsyncSession, company_id: UUID | str, *, today: str | None = None, checks: Sequence[CheckId] | None = None
) -> UnexplainedList:
  """listUnexplained: every check run for the company, the queue. The checks run in turn: they share one session."""
  ctx = _context_of(session, company_id, today)
  rows: list[UnexplainedRow] = []
  for check_id in REGISTERED_CHECK_IDS if checks is None else checks:
    check = get_check_definition(check_id)
    rows += [_row_of(ctx.company_id, check, run) for run in await _safe_run(ctx, check)]
  rows.sort(key=_row_order)
  counts: dict[CheckStatus, int] = {"unexplained": 0, "cannot_check": 0, "ok": 0}
  for row in rows:
    counts[row["status"]] += 1
  return {"as_of": ctx.today, "counts": counts, "items": rows[:MAX_LIST_ROWS], "truncated": max(0, len(rows) - MAX_LIST_ROWS)}


def _overall_status(runs: Sequence[CheckRun[Any]]) -> CheckStatus:
  """overallStatus: the worst status of a check's results; ok only when every subject is ok."""
  statuses = {run["status"] for run in runs}
  if "unexplained" in statuses:
    return "unexplained"
  return "ok" if statuses == {"ok"} else "cannot_check"


def _definition_of(check_id: str) -> AnyCheckDefinition | UnexplainedRefusal:
  return _BY_ID.get(check_id) or UnexplainedRefusal(
    code="UNEXPLAINED_CHECK_NOT_FOUND",
    message_sv=f"Kontrollen {js_string(check_id)} finns inte. Giltiga kontroller: {', '.join(CHECK_IDS)}.",
    details={"check_id": check_id, "valid": list(CHECK_IDS)},
  )


async def get_unexplained_check(
  session: AsyncSession, company_id: UUID | str, check_id: str, *, today: str | None = None
) -> UnexplainedOutcome[UnexplainedCheck]:
  """getUnexplainedCheck: one check, its definition, basis, compared figures and every subject's result."""
  check = _definition_of(check_id)
  if isinstance(check, UnexplainedRefusal):
    return check
  ctx = _context_of(session, company_id, today)
  runs = await _safe_run(ctx, check)
  return UnexplainedAnswer(
    {
      "check_id": check.id,
      "name_sv": check.name_sv,
      "name_en": check.name_en,
      "definition": check.definition,
      "definition_sv": check.definition_sv,
      "basis": check.basis,
      "unit": check.unit,
      "tolerance": check.tolerance,
      "subject_kind": check.subject_kind,
      "compares": list(check.compares),
      "next_action": check.next_action,
      "status": _overall_status(runs),
      "results": [
        {
          "status": run["status"],
          "subject": run["subject"],
          "difference": run["difference"],
          "as_of": run["as_of"],
          "summary_sv": run["summary_sv"],
          "sides": run["sides"],
          "refusal": run["refusal"],
          "facts": run.get("facts"),
          "next_action": _next_action_for(check, run["subject"]) if run["status"] == "unexplained" else None,
          "explain": _explain_handle(ctx.company_id, check, run["subject"]),
        }
        for run in runs
      ],
    }
  )


_SUBJECT_PARAMS_BY_KIND: Mapping[str, tuple[str, ...]] = {
  "company": (),
  "bank_account": ("cash_account_id",),
  "vat_period": ("period_type", "year", "period"),
}


def _pick_run(check: AnyCheckDefinition, runs: Sequence[CheckRun[Any]], params: CheckSubjectParams) -> CheckRun[Any] | UnexplainedRefusal:
  """pickRun: the subject the caller named, or the refusal with what it can name."""
  accepted = _SUBJECT_PARAMS_BY_KIND[check.subject_kind]
  sent = {key: params[key] for key in SUBJECT_PARAM_KEYS if params.get(key) is not None}
  refused = [key for key in sent if key not in accepted]
  if refused:
    valid = f" Giltiga parametrar: {', '.join(accepted)}." if accepted else " Kontrollen gäller hela bolaget."
    return UnexplainedRefusal(
      code="UNEXPLAINED_PARAMETER_NOT_ACCEPTED",
      message_sv=f"{check.name_sv} tar inte {', '.join(refused)}.{valid}",
      details={"check_id": check.id, "refused": refused, "accepted": list(accepted)},
    )
  if not sent:
    # One result, or a company-wide refusal standing in for every subject.
    if len(runs) == 1:
      return runs[0]
    return UnexplainedRefusal(
      code="UNEXPLAINED_SUBJECT_REQUIRED",
      message_sv=f"{check.name_sv} har flera resultat: ange {', '.join(accepted)} för det som ska förklaras.",
      details={"check_id": check.id, "required": list(accepted), "subjects": [_subject_params(run["subject"]) for run in runs]},
    )
  subjects = [run for run in runs if run["subject"]["kind"] != "company"]
  for run in subjects:
    if _subject_params(run["subject"]) == sent:
      return run
  return UnexplainedRefusal(
    code="UNEXPLAINED_SUBJECT_NOT_FOUND",
    message_sv=f"{check.name_sv} har inget resultat för {', '.join(f'{key}={value}' for key, value in sent.items())}.",
    details={"check_id": check.id, "subjects": [_subject_params(run["subject"]) for run in subjects]},
  )


async def explain_unexplained(
  session: AsyncSession,
  company_id: UUID | str,
  check_id: str,
  params: CheckSubjectParams,
  *,
  limit: int | None = None,
  offset: int | None = None,
  today: str | None = None,
) -> UnexplainedOutcome[UnexplainedExplanation]:
  """explainUnexplained: one subject's difference, its parts and the items behind them, paged."""
  check = _definition_of(check_id)
  if isinstance(check, UnexplainedRefusal):
    return check
  ctx = _context_of(session, company_id, today)
  run = _pick_run(check, await _safe_run(ctx, check), params)
  if isinstance(run, UnexplainedRefusal):
    return run
  limit = min(max(DEFAULT_ITEM_LIMIT if limit is None else limit, 1), MAX_ITEM_LIMIT)
  offset = max(offset or 0, 0)

  breakdown: CheckBreakdown = {"parts": [], "items": [], "residual": None, "reconciles": False}
  refusal = run["refusal"]
  if run["status"] != "cannot_check":
    try:
      async with ctx.session.begin_nested():
        breakdown = await check.explain(ctx, run)
    except Exception as err:
      # The difference stands (it was computed); only its parts could not be read.
      refusal = source_failed(check.id, f"{check.name_sv}, förklaringen", err)
      breakdown["note"] = "The difference was computed, but the items behind it could not be read."
  page, total, next_offset = page_of(breakdown["items"], limit=limit, offset=offset)
  return UnexplainedAnswer(
    {
      "check_id": check.id,
      "name_sv": check.name_sv,
      "status": run["status"],
      "subject": run["subject"],
      "difference": run["difference"],
      "unit": check.unit,
      "as_of": run["as_of"],
      "summary_sv": run["summary_sv"],
      "sides": run["sides"],
      "refusal": refusal,
      "parts": breakdown["parts"],
      "residual": breakdown["residual"],
      "reconciles": breakdown["reconciles"],
      "note": breakdown.get("note"),
      "items": {"list": page, "total": total, "offset": offset, "next_offset": next_offset},
      # The explanation knows what the difference is made of; the definition only the usual cause (crm#1310).
      "next_action": (breakdown.get("next_action") or _next_action_for(check, run["subject"])) if run["status"] == "unexplained" else None,
    }
  )


async def summarize_unexplained(session: AsyncSession, company_id: UUID | str, *, today: str | None = None) -> UnexplainedBriefing:
  """summarizeUnexplained: the agent briefing's block."""
  queue = await list_unexplained(session, company_id, today=today)
  top: list[UnexplainedBriefingRow] = []
  for row in [r for r in queue["items"] if r["status"] == "unexplained"][:BRIEFING_TOP]:
    named: UnexplainedBriefingRow = {"check_id": row["check_id"], "name_sv": row["name_sv"], "difference": row["difference"], "unit": row["unit"]}
    if row["subject"]["kind"] == "bank_account":
      named["subject"] = row["subject"]["account_number"]
    elif row["subject"]["kind"] == "vat_period":
      named["subject"] = row["subject"]["label"]
    top.append(named)
  return {
    "tool": "gnubok_list_unexplained",
    "as_of": queue["as_of"],
    "unexplained": queue["counts"]["unexplained"],
    "cannot_check": queue["counts"]["cannot_check"],
    "top": top,
  }
