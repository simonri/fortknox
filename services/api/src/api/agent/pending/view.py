"""A pending operation as the v1 REST API shows it (port of src/lib/pending-operations/view.ts): one shape for the list, the detail, the
approve and reject answers and a staged write's 202.

`params` (the raw staged input: invoice lines, supplier details, voucher descriptions) is left out, as the MCP list leaves it out (GDPR
Art. 5(1)(c)): `preview` is the approver's summary, and the entity endpoints read the full record."""

from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal, get_args
from uuid import UUID

from pydantic import Field

from api.agent.pending.operation_number import operation_number_of
from api.agent.pending.task_state import PendingOperationTaskState, pending_operation_task_state
from api.common.zod import ZInt, ZodModel, ZString, uuid

type PendingOperationStatus = Literal["pending", "committing", "committed", "rejected", "failed_partial", "unknown"]

PENDING_OPERATION_STATUSES: Final[tuple[PendingOperationStatus, ...]] = get_args(PendingOperationStatus.__value__)

# The columns the view reads; never `params`.
PENDING_OPERATION_VIEW_COLUMNS: Final = (
  "id, company_id, operation_number, batch_id, operation_type, title, preview_data, status, risk_level, actor_type, actor_id, actor_label, "
  + "agent_reason, rejection_category, rejection_reason, result_data, created_at, resolved_at"
)

type _Uuid = Annotated[ZString, uuid()]


class PendingOperationLinks(ZodModel):
  self: ZString
  approve: ZString
  reject: ZString


class PendingOperationView(ZodModel):
  pending_operation_id: _Uuid
  company_id: _Uuid
  operation_number: ZInt | None = Field(
    description="The number of the proposal in its company: counts up in the order proposals are staged, set when it is staged and never "
    + 'changed. What a person sees in Fortknox as "Förslag 128", so it is the way to name a proposal to a person; requests still take '
    + "pending_operation_id. null on a proposal decided before numbers were introduced."
  )
  operation_type: ZString = Field(description="What approving it does, e.g. create_invoice, categorize_transaction.")
  title: ZString = Field(description="The one line the approver sees, in Swedish.")
  status: PendingOperationStatus = Field(
    description="pending: waiting for a decision. committing: an approval is running it. committed: done. rejected: not done (a person "
    + "said no, it expired, it was handled another way, or the commit refused it). failed_partial: the commit failed after posting "
    + "something; result.posted_ids names it. unknown: the commit was interrupted and its effects could not be verified; it is never "
    + "replayed."
  )
  task_state: PendingOperationTaskState = Field(
    description="The status in the MCP Tasks / A2A vocabulary: working (pending, committing), completed (committed), failed (the approved "
    + "commit did not go through: failed_partial, or rejected by the commit), cancelled (rejected by a person, expired or superseded). "
    + "completed, failed and cancelled never change again."
  )
  risk_level: Literal["low", "medium", "high"] = Field(description="high needs confirmed=true on approve.")
  preview: dict[str, Any] = Field(description="What approving it will do, as the approver sees it.")
  result: dict[str, Any] | None = Field(description="The outcome once resolved: the committed ids, or why it was not done. null while pending.")
  agent_reason: ZString | None = Field(
    description="Why the stager proposes it, as given when staging (`reason`, at most 500 characters): shown to the approver and kept with "
    + "the decision. null when none was given."
  )
  rejection_category: ZString | None
  rejection_reason: ZString | None
  actor_type: ZString = Field(description="Who staged it: api_key, mcp_oauth, service_account, user, agent_chat, cron, or system (a suggestion).")
  actor_id: ZString | None
  actor_label: ZString | None
  batch_id: _Uuid | None
  created_at: ZString
  resolved_at: ZString | None
  links: PendingOperationLinks


def pending_operation_path(company_id: UUID | str, id_: UUID | str) -> str:
  return f"/api/v1/companies/{company_id}/pending-operations/{id_}"


def to_pending_operation_view(row: Mapping[str, Any]) -> dict[str, Any]:
  """toPendingOperationView: a PendingOperationView of a pending_operations row with PENDING_OPERATION_VIEW_COLUMNS."""
  self = pending_operation_path(row["company_id"], row["id"])
  return {
    "pending_operation_id": row["id"],
    "company_id": row["company_id"],
    "operation_number": operation_number_of(row),
    "operation_type": row["operation_type"],
    "title": row["title"],
    "status": row["status"],
    "task_state": pending_operation_task_state(row),
    "risk_level": row["risk_level"],
    "preview": row["preview_data"] if row["preview_data"] is not None else {},
    "result": row.get("result_data"),
    "agent_reason": row.get("agent_reason"),
    "rejection_category": row.get("rejection_category"),
    "rejection_reason": row.get("rejection_reason"),
    "actor_type": row["actor_type"],
    "actor_id": row.get("actor_id"),
    "actor_label": row.get("actor_label"),
    "batch_id": row.get("batch_id"),
    "created_at": row["created_at"],
    "resolved_at": row.get("resolved_at"),
    "links": {"self": self, "approve": f"{self}/approve", "reject": f"{self}/reject"},
  }


# The worked example the v1 endpoints document.
PENDING_OPERATION_VIEW_EXAMPLE: Final = to_pending_operation_view(
  {
    "id": "9a44c0de-1f2b-4c3d-8e4f-5a6b7c8d9e0f",
    "company_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "operation_number": 128,
    "operation_type": "create_supplier",
    "title": "Skapa leverantör Clas Ohlson AB",
    "status": "pending",
    "risk_level": "medium",
    "preview_data": {"name": "Clas Ohlson AB", "supplier_type": "swedish_business"},
    "agent_reason": "Clas Ohlson AB is on three supplier invoices in the inbox and is not in the supplier register yet.",
    "actor_type": "api_key",
    "actor_id": "b1f04c2e-7d3a-4e5b-9c6d-0e1f2a3b4c5d",
    "actor_label": "Attestflöde",
    "created_at": "2026-10-15T09:12:00.000Z",
  }
)
