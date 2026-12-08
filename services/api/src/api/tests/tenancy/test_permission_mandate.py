"""Port of src/lib/permissions/__tests__/mandate.test.ts at the f55bc8614 pin (2 cases, 2 ported: the table of ten
derivations, parametrized, and today's behaviour through decide())."""

import pytest
from api.companies.member_permissions.decide import AgentPrincipal, DecideInput, decide
from api.companies.member_permissions.doors import DOOR_SPECS, DoorClass, DoorSpec
from api.companies.member_permissions.mandate import DerivedMandate, MandateKey, derive_mandate
from api.companies.member_permissions.presets import effective_person_permissions


def door(spec: DoorSpec, stageable: bool = True) -> DoorClass:
  return DoorClass(spec.permission, spec.effect, stageable, spec.or_permission)


CASES = [
  (
    "a manual key with a write scope acts by itself, high risk too",
    MandateKey("manual", ["transactions:write"]),
    {"bookkeeping.write": "self"},
    {"bookkeeping.write": True},
  ),
  (
    "a manual key reads at propose and writes at self",
    MandateKey("manual", ["transactions:read", "invoices:write"]),
    {"bookkeeping.read": "propose", "invoicing": "self"},
    {"invoicing": True},
  ),
  (
    "a service account's key commits directly, like a manual key",
    MandateKey("service_account", ["payroll:write"]),
    {"payroll.write": "self"},
    {"payroll.write": True},
  ),
  (
    "an OAuth key without the approve scope proposes",
    MandateKey("oauth", ["transactions:write", "reports:read"]),
    {"bookkeeping.write": "propose", "bookkeeping.read": "propose"},
    {},
  ),
  (
    "an OAuth key holding pending_operations:approve acts by itself, never high risk too",
    MandateKey("oauth", ["transactions:write", "pending_operations:approve"]),
    {"bookkeeping.write": "self"},
    {},
  ),
  (
    "read-only scopes read only: an invoicing read gives both permissions that open it",
    MandateKey("manual", ["customers:read", "payroll:read"]),
    {"bookkeeping.read": "propose", "invoicing": "propose", "payroll.read": "propose"},
    {},
  ),
  (
    "the higher level wins when two scopes give one permission",
    MandateKey("manual", ["invoices:read", "invoices:write"]),
    {"bookkeeping.read": "propose", "invoicing": "self"},
    {"invoicing": True},
  ),
  (
    "a read-only company gets nothing from write scopes",
    MandateKey("manual", ["transactions:read", "transactions:write"], "read"),
    {"bookkeeping.read": "propose"},
    {},
  ),
  (
    "never a permission no agent may hold",
    MandateKey("manual", ["companies:write", "service_accounts:manage"]),
    {},
    {},
  ),
  (
    "the approve scope alone opens nothing, and unknown scopes are ignored",
    MandateKey("oauth", ["pending_operations:approve", "nonsense:write"]),
    {},
    {},
  ),
]


def agent(sponsor: frozenset[str], mandate: DerivedMandate) -> AgentPrincipal:
  return AgentPrincipal(sponsor_permissions=sponsor, levels=mandate.levels, high_risk_too=mandate.high_risk_too)  # type: ignore[arg-type]


class TestDeriveMandate:
  @pytest.mark.parametrize(("name", "key", "levels", "high_risk_too"), CASES, ids=[c[0] for c in CASES])
  def test_derives_the_mandate(self, name: str, key: MandateKey, levels: dict[str, str], high_risk_too: dict[str, bool]) -> None:
    mandate = derive_mandate(key)
    assert mandate.levels == levels
    assert mandate.high_risk_too == high_risk_too

  def test_keeps_todays_behaviour_through_decide_a_manual_write_key_commits_an_oauth_key_stages(self) -> None:
    sponsor = effective_person_permissions("member")
    manual = derive_mandate(MandateKey("manual", ["transactions:write"]))
    oauth = derive_mandate(MandateKey("oauth", ["transactions:write"]))
    book = door(DOOR_SPECS["BOOK"])
    result = decide(DecideInput(agent(sponsor, manual), book, "call"))
    assert (result.outcome, result.reason) == ("allow", "MANDATE_SELF")
    result = decide(DecideInput(agent(sponsor, oauth), book, "call"))
    assert (result.outcome, result.reason) == ("stage", "PROPOSE_STAGES")
    # A read-only key reads, and is refused the write.
    reader = derive_mandate(MandateKey("manual", ["transactions:read"]))
    assert decide(DecideInput(agent(sponsor, reader), door(DOOR_SPECS["READ"], False), "call")).outcome == "allow"
    result = decide(DecideInput(agent(sponsor, reader), book, "call"))
    assert (result.outcome, result.reason) == ("deny", "MANDATE_NEVER")
