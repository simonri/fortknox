"""What an approved create_grant or revoke_grant runs (port of src/lib/grants/commit.ts), for a bank-line rule and a supplier-invoice rule
alike.

create_company_grant and revoke_company_grant (api.agent.service) are the authority: they re-check that the approver is an owner or admin,
refuse a service account relaying the decision, write the rule or its revocation, and the audit_log row behandlingshistorik dates.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service
from api.agent.grants.types import SUPPLIER_INVOICE_GRANT_OPERATION
from api.common.js_error import is_number
from api.common.structured_errors import get_error_entry


def _refusal(code: str, fallback_status: int) -> dict[str, Any]:
  entry = get_error_entry(code)
  return {"ok": False, "code": code, "message_sv": entry.message_sv if entry else code, "status": entry.http_status if entry else fallback_status}


def _credential_args(credential: Mapping[str, Any]) -> tuple[str, str | None]:
  match credential["kind"]:
    case "api_key":
      return "api_key", credential["api_key_id"]
    case "service_account":
      return "service_account", credential["service_account_id"]
    case _:
      return "any", None


def create_grant_args(
  *, company_id: UUID | str, user_id: UUID | str, pending_operation_id: str, actor: Mapping[str, Any], params: Mapping[str, Any]
) -> dict[str, Any]:
  """createGrantArgs: the create_company_grant arguments for a rule. A supplier-invoice rule sends the supplier and the line bookings, with
  no category and no business account."""
  scope, credential_id = _credential_args(params["credential"])
  pattern = params["pattern"]
  shared = {
    "company_id": company_id,
    "decided_by": user_id,
    "actor_type": actor["type"],
    "actor_label": actor.get("label"),
    "pending_operation_id": pending_operation_id,
    "operation_type": params["operation_type"],
    "counterparty_label": params["counterparty_label"],
    "amount_limit_sek": params["amount_limit_sek"],
    "monthly_limit_sek": params.get("monthly_limit_sek"),
    "credential_scope": scope,
    "credential_id": credential_id,
    "evidence": params.get("evidence") or {},
    "vat_treatment": pattern["vat_treatment"],
    "reverse_charge_kind": pattern["reverse_charge_kind"],
    "line_accounts": pattern["line_accounts"],
  }
  if params["operation_type"] == SUPPLIER_INVOICE_GRANT_OPERATION:
    return {
      **shared,
      "counterparty_key": f"supplier:{params['supplier_id']}",
      "direction": "out",
      "category": None,
      "account_number": None,
      "supplier_id": params["supplier_id"],
      "item_lines": pattern["item_lines"],
    }
  return {
    **shared,
    "counterparty_key": params["counterparty_key"],
    "direction": pattern["direction"],
    "category": pattern["category"],
    "account_number": pattern["account_number"],
  }


async def create_grant_from_operation(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, pending_operation_id: str, actor: Mapping[str, Any], params: Mapping[str, Any]
) -> dict[str, Any]:
  """createGrantFromOperation: {ok: True, data} or {ok: False, code, message_sv, status}."""
  result = await service.create_company_grant(
    session, **create_grant_args(company_id=company_id, user_id=user_id, pending_operation_id=pending_operation_id, actor=actor, params=params)
  )
  if not result.get("ok"):
    return _refusal(result.get("code") or "GRANT_INVALID", 400)
  return {
    "ok": True,
    "data": {
      "grant_id": str(result["grant_id"]),
      "version": result["version"],
      "superseded_grant_id": result.get("superseded_grant_id"),
      "counterparty_label": params["counterparty_label"],
      "amount_limit_sek": params["amount_limit_sek"],
      "valid_from": result.get("valid_from"),
    },
  }


async def revoke_grant_from_operation(
  session: AsyncSession, *, company_id: UUID | str, user_id: UUID | str, pending_operation_id: str, actor: Mapping[str, Any], params: Mapping[str, Any]
) -> dict[str, Any]:
  """revokeGrantFromOperation: the data names every posting the grant let through (at most 500 listed), newest first; `changed` is False when
  it was already revoked and nothing was written."""
  result = await service.revoke_company_grant(session, company_id, params["grant_id"], user_id, actor["type"], actor.get("label"), pending_operation_id)
  if not result.get("ok"):
    return _refusal(result.get("code") or "GRANT_NOT_FOUND", 404)
  listed, operation_type, count = result.get("postings"), result.get("operation_type"), result.get("postings_count")
  postings = listed if isinstance(listed, list) else []
  return {
    "ok": True,
    "data": {
      "grant_id": str(result["grant_id"]),
      "version": result["version"],
      "operation_type": operation_type if isinstance(operation_type, str) else "categorize_transaction",
      "counterparty_label": str(result.get("counterparty_label") or ""),
      "changed": result.get("unchanged") is not True,
      "revoked_at": result.get("revoked_at"),
      "postings": postings,
      "postings_count": count if is_number(count) else len(postings),
    },
  }
