"""What an approved enable_package or disable_package runs (port of src/lib/suggestions/package-switch.ts).

set_company_package_choice (api.agent.service) is the authority: it re-checks that the approver is an owner or admin, writes the company's
choice with who decided, and the audit_log row behandlingshistorik dates. Switching off is never refused for what is still open: the package
winds down and the answer names what keeps it visible.
"""

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Final, Literal, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service
from api.common.structured_errors import get_error_entry
from api.common.zod import OMIT, ZodModel, ZString, refine
from api.companies.modules.obligations import probe_package_obligations
from api.companies.modules.packages import PACKAGES, get_package
from api.companies.profiles import SwitchablePackageId

SWITCHABLE_PACKAGE_IDS: Final = tuple(package.id for package in PACKAGES if package.switchable)
"""The packages a company can switch: every package but Bokföring."""


class PackageSwitchParamsSchema(ZodModel):
  package_id: Annotated[ZString, refine(lambda package_id: package_id in SWITCHABLE_PACKAGE_IDS, "not a switchable package")]
  # suggestion: a detector proposed it. company: the company asked for it.
  source: Literal["suggestion", "company"] = OMIT
  # Set by stage_company_suggestion on every suggestion.
  suggestion_key: ZString = OMIT


# Swedish phrase per package_open_obligations code, for the refusal.
_OBLIGATION_PHRASES_SV: Final[Mapping[str, str]] = {
  "active_bank_connection": "en aktiv bankkoppling",
  "unpaid_customer_invoices": "obetalda kundfakturor",
  "active_recurring_invoices": "aktiva återkommande fakturor",
  "open_collection_cases": "öppna inkassoärenden",
  "open_rot_rut_payout_requests": "ROT/RUT-begäranden där utbetalningen från Skatteverket inte är bokförd",
  "unpaid_supplier_invoices": "obetalda leverantörsfakturor",
  "payments_in_flight": "betalningar som är på väg",
  "unhandled_documents": "underlag som inte är hanterade",
  "unpaid_expense_claims": "utlägg som inte är utbetalda",
  "unbooked_mileage": "resor i körjournalen som inte är bokförda",
  "active_employees": "aktiva anställda",
  "open_salary_runs": "lönekörningar som inte är bokförda",
  "unfiled_agi": "arbetsgivardeklarationer som inte är inlämnade",
  "active_assets": "inventarier som fortfarande skrivs av",
  "active_pos_connection": "ett kopplat kassasystem",
  "unbooked_pos_days": "kassadagar som inte är bokförda",
  "active_webshop_connection": "en kopplad webbshop",
  "unbooked_webshop_orders": "webbshopsordrar som inte är bokförda",
}


def _join_sv(parts: Sequence[str]) -> str:
  return "".join(parts) if len(parts) <= 1 else f"{', '.join(parts[:-1])} och {parts[-1]}"


def open_obligations_message_sv(package_id: str, obligations: Sequence[str]) -> str:
  """openObligationsMessageSv: "Lön kan inte stängas av medan det finns aktiva anställda och lönekörningar som inte är bokförda." """
  package = get_package(package_id)
  name = package.name_sv if package else package_id
  phrases = [_OBLIGATION_PHRASES_SV[code] for code in obligations if code in _OBLIGATION_PHRASES_SV]
  if not phrases:
    return f"{name} kan inte stängas av medan något är öppet där."
  return f"{name} kan inte stängas av medan det finns {_join_sv(phrases)}."


async def switch_company_package(
  session: AsyncSession,
  *,
  company_id: UUID,
  user_id: UUID,
  pending_operation_id: str,
  enabled: bool,
  params: Mapping[str, Any],
  actor: Mapping[str, Any],
) -> dict[str, Any]:
  """switchCompanyPackage: {ok: True, data} or {ok: False, code, message_sv, status, obligations?}. `user_id` is the approver, `actor` the
  credential that relayed the approval."""
  package_id = params["package_id"]
  source = params.get("source") or ("suggestion" if params.get("suggestion_key") else "company")
  result = await service.set_company_package_choice(
    session, company_id, package_id, enabled, source, user_id, actor["type"], actor.get("label"), UUID(pending_operation_id)
  )
  if not result.get("ok"):
    code = result.get("code") or "PACKAGE_SWITCH_FAILED"
    entry = get_error_entry(code)
    if code == "PACKAGE_HAS_OPEN_OBLIGATIONS":
      listed = result.get("obligations")
      obligations = listed if isinstance(listed, list) else []
      return {
        "ok": False,
        "code": code,
        "message_sv": open_obligations_message_sv(package_id, obligations),
        "status": entry.http_status if entry else 409,
        "obligations": obligations,
      }
    return {"ok": False, "code": code, "message_sv": entry.message_sv if entry else code, "status": entry.http_status if entry else 400}
  # Switched off: what is still open keeps the package winding down, read after the write so the answer and the menu agree.
  open_obligations = [] if enabled else await probe_package_obligations(session, company_id, cast(SwitchablePackageId, package_id))
  package = get_package(package_id)
  return {
    "ok": True,
    "data": {
      "package_id": package_id,
      "package_name": package.name_sv if package else package_id,
      "enabled": enabled,
      "changed": result.get("unchanged") is not True,
      "capability_config_id": result.get("capability_config_id"),
      "decided_at": result.get("decided_at"),
      "winding_down": len(open_obligations) > 0,
      "open_obligations": open_obligations,
    },
  }
