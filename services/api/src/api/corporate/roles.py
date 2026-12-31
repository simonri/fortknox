"""The company's roles over time (port of src/lib/bolaget/roles.ts; ABL 8 kap.): who sits on the board, who is VD, who signs for the
company, who audits it, who the verkliga huvudmän are. A role is end-dated, never deleted (company_roles_guard); the firmateckning text
is kept the same way (company_signatory_rules).

The first read for a company with no roles seeds them from the registry snapshot it already has (companies.tic_snapshot): no registry
call, and once only (share_register_settings.roles_seeded_at is the claim)."""

from collections.abc import Mapping
from datetime import date
from typing import Any, TypedDict, cast

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.db import as_service
from api.common.zod import js_trim
from api.corporate import people, repository
from api.corporate.capital.values import date_or_none, refused, uuid_or_none
from api.corporate.errors import bolaget_operation
from api.corporate.tic_seed import lists_representatives, roles_from_tic_snapshot, signatory_rules_from_tic_snapshot
from api.corporate.types import BOARD_MEMBER_ROLES, ROLE_LABELS_SV, CompanyRole, RegisterParty, SignatoryRule


def active_on(row: Mapping[str, Any], as_of: str) -> bool:
  """Whether a dated row holds on a day (an unknown start counts as held)."""
  return (row["valid_from"] is None or row["valid_from"] <= as_of) and (row["valid_to"] is None or row["valid_to"] >= as_of)


def day_before(iso: str) -> str:
  return add_days_iso(iso, -1)


async def seed_roles_from_snapshot(ctx: OperationContext) -> int:
  """Seed the roles and the firmateckning from the registry snapshot when the company has no roles yet; answers how many roles were
  written. Written as the service (a viewer's read may be the first). A failure leaves the company unseeded and the next read tries
  again. The claim is permanent, so nothing is claimed until the snapshot lists the representatives, and a firmateckning entered by hand
  meanwhile is kept, not seeded beside."""
  session, company_id = ctx.session, ctx.company_id
  if await repository.has_roles(session, company_id):
    return 0
  snapshot = await repository.tic_snapshot(session, company_id)
  # An empty or missing list is nothing to seed the board from: the call failed (incompleteSections), the registry has no board for the
  # firm yet, or the snapshot predates the marking of failed calls. Claiming now would seed the firmateckning alone, and the board never.
  if not lists_representatives(snapshot):
    return 0
  roles = roles_from_tic_snapshot(snapshot)
  rules = [] if await repository.has_signatory_rules(session, company_id) else signatory_rules_from_tic_snapshot(snapshot)
  if not roles and not rules:
    return 0
  async with as_service(session):
    if not await repository.claim_roles_seed(session, company_id):
      return 0
    party_by_name: dict[str, str] = {}
    for r in roles:
      key = r["name"].lower()
      if key not in party_by_name:
        party_by_name[key] = await people.ensure_register_party(ctx, {"name": r["name"], "kind": r["kind"]})
      ends_before_start = r["valid_to"] and r["valid_from"] and r["valid_to"] < r["valid_from"]
      await repository.insert_company_role(
        session,
        company_id,
        party_id=uuid_or_none(party_by_name[key]),
        role=r["role"],
        valid_from=date_or_none(r["valid_from"]),
        valid_to=date_or_none(r["valid_from"] if ends_before_start else r["valid_to"]),
        source="registry_tic",
        details={"registry_position": r["position"]} if r["position"] else {},
      )
    for rule_text in rules:
      await repository.insert_signatory_rule(session, company_id, rule_text=rule_text, source="registry_tic")
  return len(roles)


class RoleView(CompanyRole):
  party: RegisterParty | None
  label_sv: str
  active: bool


class SignatoryRuleView(SignatoryRule):
  active: bool


class RolesView(TypedDict):
  as_of: str
  roles: list[RoleView]
  signatory_rules: list[SignatoryRuleView]
  # The firmateckning in force on as_of.
  signatory_rule: str | None
  board: list[RoleView]
  ceo: RoleView | None


async def load_roles(ctx: OperationContext, as_of: str | None = None) -> RolesView:
  """The roles and firmateckning, every row with whether it holds on the day (today when None). Seeds from the snapshot first when the
  company has none."""
  day = as_of or today_iso_stockholm()
  try:
    await seed_roles_from_snapshot(ctx)
  except Exception as error:
    ctx.log.warning("[bolaget] roles seed from snapshot failed", companyId=str(ctx.company_id), error=str(error))
  rows = await repository.company_roles(ctx.session, ctx.company_id)
  parties = await people.load_register_parties(ctx.session, ctx.company_id, [r["party_id"] for r in rows])
  roles = [cast(RoleView, {**r, "party": parties.get(r["party_id"]), "label_sv": ROLE_LABELS_SV[r["role"]], "active": active_on(r, day)}) for r in rows]
  rules = [cast(SignatoryRuleView, {**r, "active": active_on(r, day)}) for r in await repository.signatory_rules(ctx.session, ctx.company_id)]
  return {
    "as_of": day,
    "roles": roles,
    "signatory_rules": rules,
    "signatory_rule": " ".join(r["rule_text"] for r in rules if r["active"]) or None,
    "board": [r for r in roles if r["active"] and r["role"] in BOARD_MEMBER_ROLES],
    "ceo": next((r for r in roles if r["active"] and r["role"] == "vd"), None),
  }


@bolaget_operation
async def add_company_role(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Add a role. The same person can hold several roles; the same role twice at once is refused.

  `input_`: {party (a PartyRef), role, valid_from, valid_to, registered_at, source ('person' when left out), decision_id, details}."""
  party, role = input_["party"], input_["role"]
  valid_from, valid_to = input_["valid_from"], input_.get("valid_to")
  people.check_party_ref(party, "personen")
  if valid_to and valid_from and valid_to < valid_from:
    return refused("BOLAGET_DATES_INVALID")
  if party_id := party.get("party_id"):
    held = [r for r in await repository.company_roles(ctx.session, ctx.company_id) if r["party_id"] == party_id and r["role"] == role]
    if any(r["valid_to"] is None or r["valid_to"] >= (valid_from or "0000-01-01") for r in held):
      return refused("COMPANY_ROLE_DUPLICATE")
  if dry_run:
    named = {"party_id": party_id} if party_id else {"name": party.get("name"), "kind": party.get("kind") or "person"}
    preview = {"party": named, "role": role, "role_label": ROLE_LABELS_SV[role], "valid_from": valid_from, "valid_to": valid_to}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  party_id = await people.ensure_register_party(ctx, party)
  role_id = await repository.insert_company_role(
    ctx.session,
    ctx.company_id,
    party_id=uuid_or_none(party_id),
    role=role,
    valid_from=date_or_none(valid_from),
    valid_to=date_or_none(valid_to),
    registered_at=date_or_none(input_.get("registered_at")),
    source=input_.get("source") or "person",
    decision_id=uuid_or_none(input_.get("decision_id")),
    details=input_.get("details") or {},
    created_by=ctx.user_id,
  )
  return OperationOutcome(ok=True, data={"company_role_id": role_id, "party_id": party_id, "role": role, "valid_from": valid_from}, created=True)


@bolaget_operation
async def end_company_role(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """End a role on a date. An ended role cannot be ended again.

  `input_`: {company_role_id, valid_to, reason, decision_id}."""
  role, valid_to = await repository.company_role(ctx.session, ctx.company_id, input_["company_role_id"]), input_["valid_to"]
  if role is None:
    return refused("COMPANY_ROLE_NOT_FOUND")
  if role["valid_to"] is not None:
    return refused("COMPANY_ROLE_ALREADY_ENDED")
  if role["valid_from"] and valid_to < role["valid_from"]:
    return refused("BOLAGET_DATES_INVALID")
  if dry_run:
    preview = {"company_role_id": role["id"], "role": role["role"], "role_label": ROLE_LABELS_SV[role["role"]], "valid_to": valid_to}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)
  # The decision that ended it (a stämma's election) rides in details: decision_id names the one that started it.
  ended_by = {"end_reason": input_.get("reason"), "ended_by_decision_id": input_.get("decision_id")}
  details = {**(role["details"] or {}), **{key: value for key, value in ended_by.items() if value}}
  await repository.end_role(ctx.session, ctx.company_id, role["id"], valid_to=date.fromisoformat(valid_to), details=details)
  return OperationOutcome(ok=True, data={"company_role_id": role["id"], "valid_to": valid_to})


@bolaget_operation
async def set_signatory_rule(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """Set the firmateckning from a date: the rule in force ends the day before, the new one starts.

  `input_`: {rule_text, valid_from, registered_at, source ('person' when left out), decision_id}."""
  rule_text, valid_from = js_trim(input_["rule_text"]), input_["valid_from"]
  if not rule_text:
    return refused("VALIDATION_ERROR")
  in_force = [r for r in await repository.signatory_rules(ctx.session, ctx.company_id) if r["valid_to"] is None]
  if any(r["valid_from"] is not None and r["valid_from"] >= valid_from for r in in_force):
    return refused("BOLAGET_DATES_INVALID")
  end_on = day_before(valid_from)
  if dry_run:
    ends = [{"rule_text": r["rule_text"], "valid_to": end_on} for r in in_force]
    return OperationOutcome(ok=True, dry_run=True, preview={"rule_text": rule_text, "valid_from": valid_from, "ends": ends})
  ended = [r["id"] for r in in_force]
  await repository.end_open_signatory_rules(ctx.session, ctx.company_id, ended, date.fromisoformat(end_on))
  rule_id = await repository.insert_signatory_rule(
    ctx.session,
    ctx.company_id,
    rule_text=rule_text,
    valid_from=date.fromisoformat(valid_from),
    registered_at=date_or_none(input_.get("registered_at")),
    source=input_.get("source") or "person",
    decision_id=uuid_or_none(input_.get("decision_id")),
    created_by=ctx.user_id,
  )
  return OperationOutcome(ok=True, data={"signatory_rule_id": rule_id, "rule_text": rule_text, "valid_from": valid_from, "ended_rule_ids": ended}, created=True)
