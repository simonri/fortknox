"""Port of src/lib/permissions/__tests__/decide.test.ts at the f55bc8614 pin (6 cases, 6 ported, as 38 parametrized rows).

decide() as a table: principal x permission x level x effect x risk x action. Every rule of the model has a row.
"""

from collections.abc import Mapping

import pytest
from api.companies.member_permissions.catalog import Permission
from api.companies.member_permissions.decide import AgentPrincipal, DecideInput, MandateLevel, PersonPrincipal, Principal, decide
from api.companies.member_permissions.doors import DoorClass, DoorEffect
from api.companies.member_permissions.presets import effective_person_permissions


def door(permission: Permission, effect: DoorEffect, stageable: bool, or_permission: Permission | None = None) -> DoorClass:
  return DoorClass(permission=permission, effect=effect, stageable=stageable, or_permission=or_permission)


def person(role: str) -> Principal:
  return PersonPrincipal(permissions=effective_person_permissions(role))


def agent(
  levels: Mapping[Permission, MandateLevel],
  *,
  sponsor: str = "owner",
  high_risk_too: Mapping[Permission, bool] | None = None,
) -> Principal:
  return AgentPrincipal(sponsor_permissions=effective_person_permissions(sponsor), levels=levels, high_risk_too=high_risk_too or {})


LEDGER_STAGED = door("bookkeeping.write", "ledger", True)
LEDGER_DIRECT = door("bookkeeping.write", "ledger", False)
RECORD_STAGED = door("invoicing", "record", True)
RECORD_DIRECT = door("invoicing", "record", False)
HOUSE = door("bookkeeping.write", "housekeeping", False)
READ = door("bookkeeping.read", "read", False)
INVOICE_READ = door("bookkeeping.read", "read", False, "invoicing")
SETTINGS = door("settings", "record", True)
MEMBERS = door("members", "record", False)

type Row = tuple[str, DecideInput, str, str]


def _params(rows: list[Row]) -> list[object]:
  return [pytest.param(i, outcome, reason, id=name) for name, i, outcome, reason in rows]


PEOPLE_ROWS: list[Row] = [
  ("member writes the books", DecideInput(person("member"), LEDGER_DIRECT, "call"), "allow", "PERSON_HAS_PERMISSION"),
  ("viewer cannot write the books", DecideInput(person("viewer"), LEDGER_DIRECT, "call"), "deny", "PERMISSION_MISSING"),
  ("viewer reads", DecideInput(person("viewer"), READ, "call"), "allow", "PERSON_HAS_PERMISSION"),
  ("member cannot change settings", DecideInput(person("member"), SETTINGS, "call"), "deny", "PERMISSION_MISSING"),
  ("admin changes settings", DecideInput(person("admin"), SETTINGS, "call"), "allow", "PERSON_HAS_PERMISSION"),
  (
    "invoicer reads invoices through the second permission",
    DecideInput(person("invoicer"), INVOICE_READ, "call"),
    "allow",
    "PERSON_HAS_PERMISSION",
  ),
  ("invoicer cannot read the books", DecideInput(person("invoicer"), READ, "call"), "deny", "PERMISSION_MISSING"),
  (
    "a person approves high risk in the app",
    DecideInput(person("member"), LEDGER_STAGED, "approve", risk="high"),
    "allow",
    "PERSON_HAS_PERMISSION",
  ),
  (
    "a person approves a web-only type",
    DecideInput(person("admin"), SETTINGS, "approve", web_only=True),
    "allow",
    "PERSON_HAS_PERMISSION",
  ),
  ("an unknown role holds nothing", DecideInput(person("superuser"), READ, "call"), "deny", "PERMISSION_MISSING"),
]

WHO_MAY_HOLD_ROWS: list[Row] = [
  (
    "never holds members, whatever the mandate",
    DecideInput(agent({"members": "self"}), MEMBERS, "call"),
    "deny",
    "AGENT_NEVER_HOLDS",
  ),
  (
    "never holds settings, even to propose",
    DecideInput(agent({"settings": "propose"}), SETTINGS, "call"),
    "deny",
    "AGENT_NEVER_HOLDS",
  ),
  (
    "never exceeds its sponsor",
    DecideInput(agent({"bookkeeping.write": "self"}, sponsor="viewer"), LEDGER_DIRECT, "call"),
    "deny",
    "SPONSOR_LACKS_PERMISSION",
  ),
  (
    "a narrowed sponsor narrows the agent",
    DecideInput(
      AgentPrincipal(
        sponsor_permissions=effective_person_permissions("member", {"bookkeeping.write": False}),
        levels={"bookkeeping.write": "self"},
        high_risk_too={},
      ),
      LEDGER_DIRECT,
      "call",
    ),
    "deny",
    "SPONSOR_LACKS_PERMISSION",
  ),
  ("a missing level is never", DecideInput(agent({}), READ, "call"), "deny", "MANDATE_NEVER"),
  ("level never", DecideInput(agent({"bookkeeping.write": "never"}), LEDGER_STAGED, "call"), "deny", "MANDATE_NEVER"),
]

_PROPOSE_ALL = agent({"bookkeeping.read": "propose", "bookkeeping.write": "propose", "invoicing": "propose"})
_SELF_ALL = agent({"bookkeeping.read": "self", "bookkeeping.write": "self", "invoicing": "self"})

CALLING_ROWS: list[Row] = [
  ("propose stages a ledger write", DecideInput(_PROPOSE_ALL, LEDGER_STAGED, "call"), "stage", "PROPOSE_STAGES"),
  (
    "propose is refused a ledger write that cannot stage",
    DecideInput(_PROPOSE_ALL, LEDGER_DIRECT, "call"),
    "deny",
    "STAGE_REQUIRED",
  ),
  ("propose stages a register write", DecideInput(_PROPOSE_ALL, RECORD_STAGED, "call"), "stage", "PROPOSE_STAGES"),
  (
    "propose is refused a register write that cannot stage",
    DecideInput(_PROPOSE_ALL, RECORD_DIRECT, "call"),
    "deny",
    "STAGE_REQUIRED",
  ),
  ("propose keeps house", DecideInput(_PROPOSE_ALL, HOUSE, "call"), "allow", "HOUSEKEEPING"),
  ("propose reads", DecideInput(_PROPOSE_ALL, READ, "call"), "allow", "READ"),
  ("self writes the books directly", DecideInput(_SELF_ALL, LEDGER_DIRECT, "call"), "allow", "MANDATE_SELF"),
  ("self uses a staging door as it is", DecideInput(_SELF_ALL, LEDGER_STAGED, "call"), "allow", "MANDATE_SELF"),
  ("self writes a register directly", DecideInput(_SELF_ALL, RECORD_DIRECT, "call"), "allow", "MANDATE_SELF"),
]

_PROPOSE_WRITE = agent({"bookkeeping.write": "propose"})
_SELF_WRITE = agent({"bookkeeping.write": "self"})
_SELF_HIGH_TOO = agent({"bookkeeping.write": "self"}, high_risk_too={"bookkeeping.write": True})
_HIGH_TOO_ELSEWHERE = agent({"bookkeeping.write": "self"}, high_risk_too={"invoicing": True})

APPROVING_ROWS: list[Row] = [
  (
    "propose cannot approve its own proposal",
    DecideInput(_PROPOSE_WRITE, LEDGER_STAGED, "approve", risk="low", self_approval=True),
    "deny",
    "SELF_APPROVAL",
  ),
  (
    "propose sends another proposal to a person",
    DecideInput(_PROPOSE_WRITE, LEDGER_STAGED, "approve", risk="low"),
    "sign",
    "PROPOSE_NEEDS_PERSON",
  ),
  (
    "self approves low risk",
    DecideInput(_SELF_WRITE, LEDGER_STAGED, "approve", risk="low", self_approval=True),
    "allow",
    "MANDATE_SELF",
  ),
  ("self approves medium risk", DecideInput(_SELF_WRITE, LEDGER_STAGED, "approve", risk="medium"), "allow", "MANDATE_SELF"),
  (
    "self needs a person for high risk",
    DecideInput(_SELF_WRITE, LEDGER_STAGED, "approve", risk="high"),
    "sign",
    "HIGH_RISK_NEEDS_PERSON",
  ),
  ("an unknown risk counts as high", DecideInput(_SELF_WRITE, LEDGER_STAGED, "approve"), "sign", "HIGH_RISK_NEEDS_PERSON"),
  (
    "high risk too lets self approve high risk",
    DecideInput(_SELF_HIGH_TOO, LEDGER_STAGED, "approve", risk="high"),
    "allow",
    "HIGH_RISK_TOO",
  ),
  (
    "high risk too is per permission",
    DecideInput(_HIGH_TOO_ELSEWHERE, LEDGER_STAGED, "approve", risk="high"),
    "sign",
    "HIGH_RISK_NEEDS_PERSON",
  ),
  (
    "a web-only type always needs a person",
    DecideInput(_SELF_HIGH_TOO, LEDGER_STAGED, "approve", risk="low", web_only=True),
    "sign",
    "WEB_ONLY",
  ),
  (
    "a web-only type of a permission the agent never holds is refused",
    DecideInput(agent({"settings": "self"}), SETTINGS, "approve", web_only=True),
    "deny",
    "AGENT_NEVER_HOLDS",
  ),
  (
    "never refuses before anything else",
    DecideInput(agent({"bookkeeping.write": "never"}), LEDGER_STAGED, "approve", web_only=True),
    "deny",
    "MANDATE_NEVER",
  ),
]


def _check(decide_input: DecideInput, outcome: str, reason: str) -> None:
  decision = decide(decide_input)
  assert (decision.outcome, decision.reason) == (outcome, reason)


class TestDecidePeople:
  @pytest.mark.parametrize(("decide_input", "outcome", "reason"), _params(PEOPLE_ROWS))
  def test_row(self, decide_input: DecideInput, outcome: str, reason: str) -> None:
    _check(decide_input, outcome, reason)

  def test_names_the_permission_it_decided_on(self) -> None:
    assert decide(DecideInput(person("invoicer"), INVOICE_READ, "call")).permission == "invoicing"
    assert decide(DecideInput(person("viewer"), INVOICE_READ, "call")).permission == "bookkeeping.read"


class TestDecideAgentsWhoMayHoldWhat:
  @pytest.mark.parametrize(("decide_input", "outcome", "reason"), _params(WHO_MAY_HOLD_ROWS))
  def test_row(self, decide_input: DecideInput, outcome: str, reason: str) -> None:
    _check(decide_input, outcome, reason)


class TestDecideAgentsCallingADoor:
  @pytest.mark.parametrize(("decide_input", "outcome", "reason"), _params(CALLING_ROWS))
  def test_row(self, decide_input: DecideInput, outcome: str, reason: str) -> None:
    _check(decide_input, outcome, reason)

  def test_takes_the_better_mandate_of_a_door_that_two_permissions_open(self) -> None:
    principal = agent({"bookkeeping.read": "never", "invoicing": "self"}, sponsor="member")
    decision = decide(DecideInput(principal, INVOICE_READ, "call"))
    assert (decision.outcome, decision.permission) == ("allow", "invoicing")
    invoicers_agent = agent({"bookkeeping.read": "self", "invoicing": "propose"}, sponsor="invoicer")
    decision = decide(DecideInput(invoicers_agent, INVOICE_READ, "call"))
    assert (decision.outcome, decision.reason, decision.permission) == ("allow", "READ", "invoicing")


class TestDecideAgentsApprovingAStagedOperation:
  @pytest.mark.parametrize(("decide_input", "outcome", "reason"), _params(APPROVING_ROWS))
  def test_row(self, decide_input: DecideInput, outcome: str, reason: str) -> None:
    _check(decide_input, outcome, reason)
