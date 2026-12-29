"""The register of ställda säkerheter and eventualförpliktelser (port of src/lib/commitments/securities.ts). Rows are dated, never
deleted: a released security gets valid_to. The årsredovisning note text is generated from the rows that hold on the balance date
(note_text.py)."""

from collections.abc import Mapping
from functools import partial
from typing import Any, cast

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.commitments_switch import commitments_enabled_for
from api.common.dates import today_iso_stockholm
from api.corporate.capital.values import refused
from api.corporate.commitments import repository
from api.corporate.commitments.agreements import check_references
from api.corporate.commitments.columns import columns_from, unavailable, validity_refusal
from api.corporate.commitments.note_text import security_note_texts
from api.corporate.commitments.types import SecurityView, is_pledged_security

_columns = partial(columns_from, columns=repository.SECURITY_COLUMNS, text=("in_favour_of_name", "notes"), money=("amount",))
_check_references = partial(check_references, party_field="in_favour_of_party_id", agreements=True)


def security_view(row: Mapping[str, Any]) -> SecurityView:
  columns = {column: row[column] for column in repository.SECURITY_COLUMNS}
  return cast(SecurityView, {"security_id": row["id"], "pledged": is_pledged_security(row["kind"]), **columns})


async def list_securities(ctx: OperationContext, *, balance_date: str | None = None) -> OperationOutcome:
  """data {securities, balance_date (today when None), note_texts}."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  balance_date = balance_date or today_iso_stockholm()
  rows = await repository.securities(ctx.session, ctx.company_id)
  texts = security_note_texts(rows, balance_date)
  return OperationOutcome(ok=True, data={"securities": [security_view(row) for row in rows], "balance_date": balance_date, "note_texts": texts})


async def create_security(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """input_: a CreateSecurityBody's sent fields."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  if refusal := await _check_references(ctx, input_):
    return refusal
  columns = _columns(input_)
  if dry_run:
    security = {**columns, "pledged": is_pledged_security(input_["kind"])}
    return OperationOutcome(ok=True, dry_run=True, preview={"action": "create", "security": security})
  return OperationOutcome(ok=True, created=True, data=security_view(await repository.insert_security(ctx.session, ctx.company_id, ctx.user_id, columns)))


async def update_security(ctx: OperationContext, security_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """input_: an UpdateSecurityBody's sent fields."""
  if not commitments_enabled_for(str(ctx.company_id)):
    return unavailable()
  existing = await repository.security(ctx.session, ctx.company_id, security_id)
  if not existing:
    return refused("SECURITY_NOT_FOUND")
  if refusal := await _check_references(ctx, input_):
    return refusal
  changes = _columns(input_)
  if refusal := validity_refusal(changes, existing):
    return refusal
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"action": "update", "security_id": security_id, "changes": changes})
  row = await repository.update_security(ctx.session, ctx.company_id, security_id, changes) if changes else existing
  return OperationOutcome(ok=True, data=security_view(row))
