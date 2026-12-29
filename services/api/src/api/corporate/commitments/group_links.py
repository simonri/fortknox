"""The group structure (port of src/lib/commitments/group-links.ts; company_group_links): the parent, the subsidiaries and the
associates, with ownership and votes over time and the 13xx account each holding is booked on. For the forms that prepare an
årsredovisning (the koncernförhållanden note); an enskild firma is not a group company. Consolidation (K3, koncernredovisning) is not
here."""

from collections.abc import Mapping
from functools import partial
from typing import Any, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.commitments_switch import commitments_enabled_for
from api.companies.entity_type import is_entity_type, prepares_arsredovisning
from api.corporate.capital.values import refused
from api.corporate.commitments import repository
from api.corporate.commitments.agreements import check_references
from api.corporate.commitments.columns import columns_from, unavailable, validity_refusal
from api.corporate.commitments.types import GroupLinkView

_TEXTS = ("counterparty_org_number", "counterparty_registered_office", "bas_account", "notes")
_columns = partial(columns_from, columns=repository.GROUP_LINK_COLUMNS, text=_TEXTS)


def group_link_view(row: Mapping[str, Any]) -> GroupLinkView:
  return cast(GroupLinkView, {"group_link_id": row["id"], **{column: row[column] for column in repository.GROUP_LINK_COLUMNS}})


async def group_structure_applies(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the company's legal form has a group structure to register: the forms that prepare an årsredovisning."""
  entity_type = await repository.entity_type(session, company_id)
  return is_entity_type(entity_type) and prepares_arsredovisning(entity_type)


async def list_group_links(ctx: OperationContext) -> OperationOutcome:
  """data {group_links, applies}."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  rows = await repository.group_links(ctx.session, ctx.company_id)
  applies = await group_structure_applies(ctx.session, ctx.company_id)
  return OperationOutcome(ok=True, data={"group_links": [group_link_view(row) for row in rows], "applies": applies})


async def _gate(ctx: OperationContext) -> OperationOutcome | None:
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  return None if await group_structure_applies(ctx.session, ctx.company_id) else refused("GROUP_LINKS_NOT_FOR_LEGAL_FORM")


async def _reference_refusal(ctx: OperationContext, input_: Mapping[str, Any]) -> OperationOutcome | None:
  if refusal := await check_references(ctx, input_, party_field="party_id", documents=False):
    return refusal
  linked = input_.get("linked_company_id")
  if not linked or (UUID(linked) != ctx.company_id and await repository.shares_a_team(ctx.session, ctx.company_id, linked)):
    return None
  return refused("GROUP_LINK_COMPANY_NOT_IN_TEAM")


async def create_group_link(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """input_: a CreateGroupLinkBody's sent fields."""
  if refusal := await _gate(ctx) or await _reference_refusal(ctx, input_):
    return refusal
  columns = _columns(input_)
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"action": "create", "group_link": columns})
  return OperationOutcome(ok=True, created=True, data=group_link_view(await repository.insert_group_link(ctx.session, ctx.company_id, ctx.user_id, columns)))


async def update_group_link(ctx: OperationContext, group_link_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """input_: an UpdateGroupLinkBody's sent fields."""
  if refusal := await _gate(ctx):
    return refusal
  existing = await repository.group_link(ctx.session, ctx.company_id, group_link_id)
  if not existing:
    return refused("GROUP_LINK_NOT_FOUND")
  changes = _columns(input_)
  if refusal := await _reference_refusal(ctx, input_) or validity_refusal(changes, existing):
    return refusal
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"action": "update", "group_link_id": group_link_id, "changes": changes})
  row = await repository.update_group_link(ctx.session, ctx.company_id, group_link_id, changes) if changes else existing
  return OperationOutcome(ok=True, data=group_link_view(row))
