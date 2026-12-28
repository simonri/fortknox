"""Decision receipts read from the decision log (from src/lib/suggestion-log/receipts.ts). The pure half that turns suggestion_log
rows and what they point at into receipts, which the behandlingshistorik reads, is ported; DecisionReceiptSchema, the reads by
subject and the compact MCP view come with agent.api.26.

A receipt is one suggestion_log row joined with the booked voucher's committed actor and the staged operation that carried the
decision. What was recorded at decision time (rule and policy version, checks, band, the agent's reason) is read as recorded,
null when it was not, never derived from the rules in force now.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict, get_args

from api.bookkeeping.proposal import slate_account
from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.js_collation import root_collation_key
from api.common.port_stub import PortStub

type DecisionActorType = Literal["user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"]
type CandidateSource = Literal["assistant", "rule", "catalog", "counterparty_template", "recent", "precedent", "extraction", "pending_operation"]
type SubjectKind = Literal["bank_line", "inbox_item", "operation"]
type DecisionOutcome = Literal["accepted", "changed", "manual", "dismissed"]

DECISION_ACTOR_TYPES: tuple[DecisionActorType, ...] = get_args(DecisionActorType.__value__)
CANDIDATE_SOURCES: tuple[CandidateSource, ...] = get_args(CandidateSource.__value__)
_CHECK_RESULTS = ("pass", "warn", "fail")

type Row = Mapping[str, Any]


class DecisionCandidate(TypedDict):
  source: CandidateSource
  source_id: str
  rank: int | float
  accounts: list[str]
  vat_treatment: str | None
  confidence: float | None
  model: str | None
  prompt_sha256: str | None
  matches_final: bool
  contested: bool
  agreement: float | None
  from_candidate: bool | None
  reasoning_sha256: str | None


class DecisionCheck(TypedDict):
  id: str
  result: Literal["pass", "warn", "fail"]
  detail: str | None


class DecidedBy(TypedDict):
  actor_type: DecisionActorType
  user_id: str | None
  label: str | None
  commit_method: str | None


class ProposedBy(TypedDict):
  pending_operation_id: str
  operation_type: str
  actor_type: str
  actor_id: str | None
  label: str | None
  user_id: NotRequired[str | None]
  """The person the operation was staged for; absent when not read."""
  risk_level: str | None
  model: str | None
  prompt_hash: str | None
  staged_at: str
  approved_at: str | None


class Booked(TypedDict):
  journal_entry_id: str | None
  voucher: str | None
  entry_status: str | None
  account: str | None
  vat_treatment: str | None
  supplier_invoice_id: str | None
  changed_fields: list[str]


class Evidence(TypedDict):
  transaction_id: str | None
  inbox_item_id: str | None
  document_ids: list[str]


class Confidence(TypedDict):
  value: float | None
  basis: Literal["backing", "model_reported"] | None


class DecisionReceipt(TypedDict):
  receipt_id: str
  subject_kind: SubjectKind
  decided_at: str
  outcome: DecisionOutcome
  decided_by: DecidedBy
  proposed_by: ProposedBy | None
  candidates: list[DecisionCandidate]
  chosen: DecisionCandidate | None
  booked: Booked | None
  evidence: Evidence
  confidence: Confidence
  rule_version: str | None
  policy_version: str | None
  input_hash: str | None
  checks: list[DecisionCheck] | None
  confidence_band: Literal["direct", "review"] | None
  agent_reason: str | None
  review_shown: bool | None


@dataclass(slots=True)
class ReceiptContext:
  entries: Mapping[str, Row] = field(default_factory=dict)
  operations: Mapping[str, Row] = field(default_factory=dict)
  """By the journal entry the operation booked, for rows without a pending_operation_id."""
  operations_by_id: Mapping[str, Row] = field(default_factory=dict)


def parse_decision_receipt(receipt: Mapping[str, Any]) -> Any:
  """DecisionReceiptSchema.parse: the receipt as the schema reads it, raising when it does not fit."""
  raise PortStub("src/lib/suggestion-log/receipts.ts:DecisionReceiptSchema")


def _str(value: Any) -> str | None:
  return value if isinstance(value, str) and value else None


def _num(value: Any) -> Any:
  return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _bool(value: Any) -> bool | None:
  return value if isinstance(value, bool) else None


def booked_entry_id(row: Row) -> str | None:
  """bookedEntryId: the journal entry a decision booked, read off its final."""
  final = row.get("final")
  return _str(final.get("journal_entry_id")) if isinstance(final, dict) else None


def _candidate(raw: Any) -> DecisionCandidate | None:
  source = raw.get("source") if isinstance(raw, dict) else None
  if source not in CANDIDATE_SOURCES:
    return None
  proposal = raw.get("proposal") if isinstance(raw.get("proposal"), dict) else {}
  accounts: list[str] = []
  vat = None
  if source == "extraction":
    fields = proposal.get("fields")
    read = fields.get("accounts") if isinstance(fields, dict) else None
    accounts = [a for a in read if isinstance(a, str)] if isinstance(read, list) else []
  else:
    if isinstance(proposal.get("debit_account"), str) and isinstance(proposal.get("credit_account"), str):
      accounts = [slate_account(proposal)]
    vat = _str(proposal.get("vat_treatment"))
  return {
    "source": source,
    "source_id": _str(raw.get("source_id")) or "",
    "rank": _num(raw.get("rank")) or 0,
    "accounts": accounts,
    "vat_treatment": vat,
    "confidence": _num(raw.get("confidence")),
    "model": _str(raw.get("model")),
    "prompt_sha256": _str(raw.get("prompt_sha256")),
    "matches_final": raw.get("matches_final") is True,
    "contested": raw.get("contested") is True,
    "agreement": _num(raw.get("agreement")),
    "from_candidate": _bool(raw.get("from_candidate")),
    "reasoning_sha256": _str(raw.get("reasoning_sha256")),
  }


def _checks(raw: Any) -> list[DecisionCheck] | None:
  if not isinstance(raw, list):
    return None
  return [
    {"id": c["id"], "result": c["result"], "detail": _str(c.get("detail"))}
    for c in raw
    if isinstance(c, dict) and isinstance(c.get("id"), str) and c.get("result") in _CHECK_RESULTS
  ]


def _booked(row: Row, entry: Row | None) -> Booked | None:
  final = row.get("final")
  if not isinstance(final, dict):
    return None
  changed = final.get("changed_fields")
  return {
    "journal_entry_id": _str(final.get("journal_entry_id")),
    "voucher": format_voucher(entry) if entry and entry.get("voucher_number") else None,
    "entry_status": entry.get("status") if entry else None,
    "account": _str(final.get("account")),
    "vat_treatment": _str(final.get("vat_treatment")),
    "supplier_invoice_id": _str(final.get("supplier_invoice_id")),
    "changed_fields": [f for f in changed if isinstance(f, str)] if isinstance(changed, list) else [],
  }


def _proposed_by(op: Row) -> ProposedBy:
  meta = op.get("agent_metadata") or {}
  proposed: ProposedBy = {
    "pending_operation_id": op["id"],
    "operation_type": op["operation_type"],
    "actor_type": op["actor_type"],
    "actor_id": op.get("actor_id"),
    "label": op.get("actor_label"),
    "risk_level": op.get("risk_level"),
    "model": _str(meta.get("model")),
    "prompt_hash": _str(meta.get("prompt_hash")),
    "staged_at": op["created_at"],
    "approved_at": op.get("resolved_at"),
  }
  if "user_id" in op:
    proposed["user_id"] = op["user_id"]
  return proposed


def build_decision_receipt(row: Row, ctx: ReceiptContext) -> DecisionReceipt:
  """buildDecisionReceipt."""
  suggestions = row.get("suggestions")
  candidates = [c for c in map(_candidate, suggestions if isinstance(suggestions, list) else []) if c is not None]
  acted_on = row.get("acted_on")
  chosen = candidates[acted_on] if acted_on is not None and 0 <= acted_on < len(candidates) else None
  entry_id = booked_entry_id(row)
  entry = ctx.entries.get(entry_id) if entry_id else None
  # A row that names its operation is read by it, never by voucher matching.
  if operation_id := row.get("pending_operation_id"):
    op = ctx.operations_by_id.get(operation_id)
  else:
    op = ctx.operations.get(entry_id) if entry_id else None

  # The voucher's label is the credential of the same commit: the decision is written inside the request that committed it.
  label = entry.get("committed_actor_label") if entry else None
  if label is None and op:
    label = op.get("actor_label")
  basis: Literal["backing", "model_reported"] | None = None
  if chosen and chosen["source"] != "pending_operation":
    basis = "model_reported" if chosen["source"] == "extraction" else "backing"
  band = row.get("confidence_band")
  return {
    "receipt_id": row["id"],
    "subject_kind": row["kind"],
    "decided_at": row["created_at"],
    "outcome": row["outcome"],
    "decided_by": {
      "actor_type": next((known for known in DECISION_ACTOR_TYPES if known == row["actor_type"]), "user"),
      "user_id": row.get("resolved_by"),
      "label": label,
      "commit_method": entry.get("commit_method") if entry else None,
    },
    "proposed_by": _proposed_by(op) if op else None,
    "candidates": candidates,
    "chosen": chosen,
    "booked": _booked(row, entry),
    "evidence": {
      "transaction_id": row.get("transaction_id"),
      "inbox_item_id": row.get("inbox_item_id"),
      "document_ids": [row["document_id"]] if row.get("document_id") else [],
    },
    "confidence": {"value": chosen["confidence"] if chosen else None, "basis": basis},
    "rule_version": _str(row.get("rule_version")),
    "policy_version": _str(row.get("policy_version")),
    "input_hash": _str(row.get("input_hash")),
    "checks": _checks(row.get("checks")),
    "confidence_band": band if band in ("direct", "review") else None,
    "agent_reason": _str(row.get("agent_reason")),
    "review_shown": _bool(row.get("review_shown")),
  }


def build_decision_receipts(rows: Iterable[Row], ctx: ReceiptContext) -> list[DecisionReceipt]:
  """buildDecisionReceipts: newest first; one receipt per suggestion_log row."""
  ordered = sorted(rows, key=lambda row: (root_collation_key(row["created_at"]), root_collation_key(row["id"])), reverse=True)
  return [build_decision_receipt(row, ctx) for row in ordered]


def key_legacy_operations(operations: Iterable[Row]) -> dict[str, Row]:
  """keyLegacyOperations: committed operations by the voucher they booked, for rows written before pending_operation_id was
  recorded. The latest approval wins when a voucher was somehow carried twice."""
  keyed: dict[str, Row] = {}
  for op in operations:
    key = op["journal_entry_id"] if op.get("journal_entry_id") is not None else op.get("registration_journal_entry_id")
    if not key:
      continue
    previous = keyed.get(key)
    if previous is None or (op.get("resolved_at") or "") > (previous.get("resolved_at") or ""):
      keyed[key] = op
  return keyed


def period_receipt_context(found: Mapping[str, Iterable[Row]]) -> ReceiptContext:
  """The context fetchPeriodDecisions builds from what behandlingshistorik_decisions returned."""
  return ReceiptContext(
    entries={entry["id"]: entry for entry in found["entries"]},
    operations=key_legacy_operations([*found["legacy_by_entry"], *found["legacy_by_registration"]]),
    operations_by_id={op["id"]: op for op in found["operations"]},
  )
