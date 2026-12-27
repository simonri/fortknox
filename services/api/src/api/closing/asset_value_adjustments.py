"""Nedskrivning and its reversal for one asset, ÅRL 4 kap. 5 § and K3 27 (src/lib/bokslut/assets/value-adjustment-service.ts):
the plan the approver sees (api.closing.asset_value_adjustment_plan) and the posting. `input_` is the parsed
api.closing.service.ValueAdjustmentSchema."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import posting_port
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing import repository
from api.closing.asset_chart_accounts import ensure_company_impairment_account
from api.closing.asset_component_history import load_component_splits
from api.closing.asset_components import load_active_asset
from api.closing.asset_service import get_asset
from api.closing.asset_value_adjustment_plan import build_value_adjustment_plan
from api.closing.component_depreciation import has_components
from api.common.zod import js_trim


async def preview_value_adjustment(session: AsyncSession, company_id: UUID, asset_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """The write-down or reversal as it would be posted (build_value_adjustment_plan), without writing anything: a preview
  fails exactly where the posting would."""
  asset = await load_active_asset(session, company_id, asset_id)
  try:
    periods = await repository.fiscal_period_spans(session, company_id)
    schedules = await repository.asset_depreciation_schedules(session, company_id, UUID(asset["id"]))
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to load the write-down context: {error}") from error
  posted = [row["id"] for row in schedules if row["journal_entry_id"] is not None]
  splits = await load_component_splits(session, company_id, posted) if has_components(asset) else []
  return build_value_adjustment_plan(asset=asset, input_=input_, periods=periods, schedules=schedules, splits=splits)


async def post_value_adjustment(session: AsyncSession, company_id: UUID, user_id: UUID, asset_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Post the write-down or reversal; answers {asset, entry, preview}."""
  preview = await preview_value_adjustment(session, company_id, asset_id, input_)
  asset, kind = preview["asset"], preview["kind"]
  if kind == "impairment":
    await ensure_company_impairment_account(session, company_id, user_id, preview["accumulated_account"], asset["bas_accumulated_account"])
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: value_adjustment_business_event(asset["id"], kind, preview["amount"], preview["adjustment_date"], link_basis_columns("user_created")),
    input_={
      "fiscal_period_id": preview["fiscal_period"]["id"],
      "entry_date": preview["adjustment_date"],
      "description": f"{'Nedskrivning' if kind == 'impairment' else 'Återföring av nedskrivning'}: {asset['name']}",
      "source_type": "system",
      "lines": preview["lines"],
    },
  )
  register = {
    "asset_id": asset["id"],
    "reason": js_trim(input_["reason"]),
    **{key: preview[key] for key in ("kind", "adjustment_date", "amount", "recoverable_amount", "expense_account", "accumulated_account")},
  }
  if "components" in preview:
    register["components"] = [{"component_id": line["component_id"], "amount": line["amount"]} for line in preview["components"]]
  committed = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_asset_value_adjustment", args=[draft, register])
  return {"asset": await get_asset(session, company_id, asset_id) or asset, "entry": committed["entry"], "preview": preview}


def value_adjustment_business_event(asset_id: str, kind: str, amount: Decimal, day: str, link_basis: LinkBasisColumns) -> BusinessEventDraft:
  """The business event of a write-down or reversal, for the posting port."""
  evidence = posting_evidence(link_basis)
  return {
    "kind": "asset.impaired" if kind == "impairment" else "asset.impairment_reversed",
    "category": None,
    "occurredOn": day,
    "subject": {"type": "asset", "id": asset_id},
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("assetValueAdjustment"),
    "jurisdiction": "SE",
  }
