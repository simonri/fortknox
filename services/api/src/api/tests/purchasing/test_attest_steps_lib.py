"""Port of src/lib/supplier-invoices/__tests__/attest-steps.test.ts (16): ordered attest steps and substitutes (#192) in
attest_policy.py: förattest per project first, then the attest, and a substitute attesting in an attester's place
(ported early by purchasing.delta.02).

The SQL twin the TS proves against is this same Python here (DECISIONS): there is one copy of the rules.
"""

import random
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from typing import Any

from api.supplier_invoices.attest_policy import (
  NO_ATTEST_POLICY,
  acts_for,
  attest_askees,
  attest_progress,
  attests_at_any_step,
  invoice_projects,
  pre_attest_groups,
  rule_on_approval,
  rule_on_rejection,
)
from api.tests.purchasing.test_attest_policy_lib import has

D = Decimal
# Projektledare Petra (P100) and Pål (P200), ekonomi Eva and the CEO Ville, Cilla registers.
PETRA, PAL, EVA, VILLE, CILLA, BOSSE = "p-petra", "p-pal", "e-eva", "v-ville", "c-cilla", "b-bosse"
_clock = count()


def policy(**overrides: Any) -> dict[str, Any]:
  return {**NO_ATTEST_POLICY, "enabled": True, "attesters": [EVA, VILLE], "project_attesters": {"P100": [PETRA], "P200": [PAL]}, **overrides}


def invoice(projects: Sequence[str | None] | None = None, **overrides: Any) -> dict[str, Any]:
  row = {"user_id": CILLA, "total": D(10000), "currency": "SEK", "total_sek": None, "exchange_rate": None, "is_credit_note": False}
  return {**row, **({"projects": list(projects)} if projects is not None else {}), **overrides}


def at() -> str:
  return (datetime(2026, 11, 7, 9, tzinfo=UTC) + timedelta(minutes=next(_clock))).isoformat().replace("+00:00", "Z")


def pre(user_id: str, on_behalf_of: str | None = None) -> dict[str, Any]:
  return {"user_id": user_id, "decision": "approved", "decided_at": at(), "stage": "pre", "on_behalf_of": on_behalf_of}


def fin(user_id: str, on_behalf_of: str | None = None) -> dict[str, Any]:
  return {**pre(user_id, on_behalf_of), "stage": "final"}


def away(user_id: str, substitute_user_id: str) -> dict[str, str]:
  return {"user_id": user_id, "substitute_user_id": substitute_user_id}


def refused(code: str, reason: str | None = None) -> dict[str, Any]:
  return {"kind": "refused", "code": code, **({"reason": reason} if reason else {})}


def test_reads_each_lines_project_else_the_invoices_and_the_invoices_own_without_lines() -> None:
  assert invoice_projects({"6": "P100"}, []) == ["P100"]
  assert invoice_projects(None, []) == [None]
  assert invoice_projects({"6": "P100"}, [{"dimensions": {"6": "P200"}}, {"dimensions": {}}, {"dimensions": {"1": "KS1"}}]) == ["P200", "P100"]
  assert invoice_projects({}, [{"dimensions": {"6": " P200 "}}, {"dimensions": {"6": ""}}]) == ["P200", None]
  # As the verifikat books it: an empty value on a line clears the invoice's project.
  assert invoice_projects({"6": "P100"}, [{"dimensions": {"6": ""}}, {"dimensions": {"6": "P200"}}]) == [None, "P200"]


class TestPreAttestGroups:
  def test_routes_each_project_to_its_attesters_and_lines_without_one_to_the_default(self) -> None:
    p = policy(pre_attesters=[BOSSE])
    assert pre_attest_groups(p, invoice(["P200", "P100"])) == [{"project": "P100", "attesters": [PETRA]}, {"project": "P200", "attesters": [PAL]}]
    assert pre_attest_groups(p, invoice(["P100", None])) == [{"project": "P100", "attesters": [PETRA]}, {"project": None, "attesters": [BOSSE]}]
    # A project nobody is named for goes to the default förattestants, once however many there are.
    assert pre_attest_groups(p, invoice(["P900", "P901"])) == [{"project": None, "attesters": [BOSSE]}]
    assert pre_attest_groups(p, invoice()) == [{"project": None, "attesters": [BOSSE]}]

  def test_asks_none_of_a_line_without_a_routed_project_when_there_is_no_default(self) -> None:
    assert pre_attest_groups(policy(), invoice([None])) == []
    assert pre_attest_groups(policy(), invoice(["P100", None])) == [{"project": "P100", "attesters": [PETRA]}]
    assert pre_attest_groups(NO_ATTEST_POLICY, invoice(["P100"])) == []


class TestOrderedSteps:
  def test_lets_only_the_project_leader_approve_first_and_ekonomi_after(self) -> None:
    p, inv = policy(), invoice(["P100"])
    assert rule_on_approval(p, "accrual", inv, [], EVA) == refused("ATTEST_NOT_ALLOWED", "other_step")
    assert rule_on_approval(p, "accrual", inv, [], PAL) == refused("ATTEST_NOT_ALLOWED", "not_attester")
    first = {"kind": "record", "satisfies": False, "remaining_after": [EVA, VILLE], "step": 1, "limit_sek": None, "stage": "pre"}
    assert rule_on_approval(p, "accrual", inv, [], PETRA) == first
    trail = [pre(PETRA)]
    has(attest_progress(p, "accrual", inv, trail), stage="final", remaining=[EVA, VILLE], pre_approved_by=[PETRA], satisfied=False)
    assert rule_on_approval(p, "accrual", inv, trail, PETRA) == refused("ATTEST_ALREADY_GIVEN")
    second = {"kind": "record", "satisfies": True, "remaining_after": [], "step": 2, "limit_sek": None, "stage": "final"}
    assert rule_on_approval(p, "accrual", inv, trail, EVA) == second

  def test_needs_a_forattest_for_every_project_one_approval_covering_every_group_of_its_giver(self) -> None:
    p, inv = policy(), invoice(["P100", "P200"])
    after_petra = attest_progress(p, "accrual", inv, [pre(PETRA)])
    has(after_petra, stage="pre", remaining=[PAL], approvals_needed=2)
    assert [group["done"] for group in after_petra["pre_groups"]] == [True, False]
    has(rule_on_approval(p, "accrual", inv, [pre(PETRA)], EVA), kind="refused", reason="other_step")
    has(attest_progress(p, "accrual", inv, [pre(PETRA), pre(PAL)]), stage="final", remaining=[EVA, VILLE])
    # Petra leads both projects: her one approval is both förattests.
    both = policy(project_attesters={"P100": [PETRA], "P200": [PETRA, PAL]})
    has(attest_progress(both, "accrual", inv, [pre(PETRA)]), stage="final")

  def test_never_lets_one_person_give_both_steps_of_an_invoice(self) -> None:
    # Eva is project leader of P100 and an attester: her förattest leaves the attest to Ville.
    p, inv = policy(project_attesters={"P100": [EVA]}), invoice(["P100"])
    has(rule_on_approval(p, "accrual", inv, [], EVA), kind="record", stage="pre", satisfies=False, remaining_after=[VILLE])
    trail = [pre(EVA)]
    assert rule_on_approval(p, "accrual", inv, trail, EVA) == refused("ATTEST_ALREADY_GIVEN")
    has(attest_progress(p, "accrual", inv, trail), eligible=[VILLE], remaining=[VILLE], blocked=False)
    # Under mode all, whoever förattested is no longer asked to attest.
    has(rule_on_approval({**p, "mode": "all"}, "accrual", inv, trail, VILLE), kind="record", satisfies=True)
    # With nobody left for the attest, the invoice is blocked.
    has(attest_progress({**p, "attesters": [EVA]}, "accrual", inv, trail), blocked=True, satisfied=False)

  def test_keeps_the_registrant_out_and_blocks_a_project_nobody_else_can_forattest(self) -> None:
    p, inv = policy(), invoice(["P100"], user_id=PETRA)
    assert rule_on_approval(p, "accrual", inv, [], PETRA) == refused("ATTEST_NOT_ALLOWED", "registrant")
    has(attest_progress(p, "accrual", inv, []), stage="pre", blocked=True, remaining=[])
    has(attest_progress({**p, "preparer_may_attest": True}, "accrual", inv, []), blocked=False, remaining=[PETRA])

  def test_applies_no_limit_to_a_forattest_and_the_limits_to_the_attest_after_it(self) -> None:
    limits = {PETRA: D(1000), EVA: D(5000)}
    p, inv = policy(), invoice(["P100"], total=D(20000))
    has(rule_on_approval(p, "accrual", inv, [], PETRA, limits=limits), kind="record", stage="pre", limit_sek=None)
    has(rule_on_approval(p, "accrual", inv, [], PETRA, limits=limits, via_key=True, key_ceiling=D(50000)), kind="record", stage="pre")
    trail = [pre(PETRA)]
    has(rule_on_approval(p, "accrual", inv, trail, EVA, limits=limits), kind="refused", code="ATTEST_LIMIT_EXCEEDED", reason="limit")
    has(attest_progress(p, "accrual", inv, trail, None, limits), remaining=[VILLE], needs_covering=True)

  def test_completes_with_the_forattest_when_the_attest_was_given_before_it_was_asked_for(self) -> None:
    p, inv = policy(), invoice(["P100"])
    # Eva attested before the company named project attesters.
    trail = [{"user_id": EVA, "decision": "approved", "decided_at": at()}]
    has(attest_progress(p, "accrual", inv, trail), stage="pre", approved_by=[EVA], satisfied=False)
    has(rule_on_approval(p, "accrual", inv, trail, PETRA), kind="record", stage="pre", satisfies=True, step=2)

  def test_starts_the_forattest_over_after_a_rejection_which_any_step_may_give(self) -> None:
    p, inv = policy(), invoice(["P100"])
    assert rule_on_rejection(p, "accrual", inv, EVA) == {"kind": "record"}
    assert rule_on_rejection(p, "accrual", inv, PETRA) == {"kind": "record"}
    assert rule_on_rejection(p, "accrual", inv, PAL) == refused("ATTEST_NOT_ALLOWED", "not_attester")
    trail = [pre(PETRA), {"user_id": EVA, "decision": "rejected", "decided_at": at()}]
    has(attest_progress(p, "accrual", inv, trail), stage="pre", remaining=[PETRA])


class TestSubstitutes:
  def test_lets_the_substitute_attest_in_the_attesters_place_with_their_limit_recorded_for_them(self) -> None:
    limits = {EVA: D(50000), BOSSE: D(1000)}
    p, inv = policy(project_attesters={}, substitutes=[away(EVA, BOSSE)]), invoice(total=D(20000))
    assert acts_for(p, BOSSE) == [BOSSE, EVA]
    assert attests_at_any_step(p, BOSSE)
    ruling = {"kind": "record", "satisfies": True, "remaining_after": [], "step": 1, "limit_sek": D(50000), "on_behalf_of": EVA}
    assert rule_on_approval(p, "accrual", inv, [], BOSSE, limits=limits) == ruling
    # Eva's place is taken: neither she nor another substitute of hers gives it again.
    trail, everyone = [fin(BOSSE, EVA)], {**p, "mode": "all"}
    has(attest_progress(everyone, "accrual", inv, trail, None, limits), approved_by=[EVA], remaining=[VILLE])
    assert rule_on_approval(everyone, "accrual", inv, trail, EVA, limits=limits) == refused("ATTEST_ALREADY_GIVEN")

  def test_stands_in_for_a_project_leader_at_the_forattest_and_the_mail_asks_the_substitute(self) -> None:
    p, inv = policy(substitutes=[away(PETRA, BOSSE)]), invoice(["P100"])
    progress = attest_progress(p, "accrual", inv, [])
    assert progress["stand_ins"] == [{"user_id": BOSSE, "for_user_id": PETRA}]
    assert attest_askees(progress) == [PETRA, BOSSE]
    has(rule_on_approval(p, "accrual", inv, [], BOSSE), kind="record", stage="pre", on_behalf_of=PETRA)
    assert rule_on_rejection(p, "accrual", inv, BOSSE) == {"kind": "record", "on_behalf_of": PETRA}

  def test_is_still_one_person_who_uses_their_own_place_and_approves_once(self) -> None:
    # Ville stands in for Eva and attests in his own right too.
    p, inv = policy(project_attesters={}, two_step_from_sek=D(0), substitutes=[away(EVA, VILLE)]), invoice()
    ruling = rule_on_approval(p, "accrual", inv, [], VILLE)
    has(ruling, kind="record", satisfies=False, step=1)
    assert "on_behalf_of" not in ruling
    # Having approved as himself, he cannot approve again as Eva: two steps need two people.
    assert rule_on_approval(p, "accrual", inv, [fin(VILLE)], VILLE) == refused("ATTEST_ALREADY_GIVEN")
    assert "stand_ins" not in attest_progress(p, "accrual", inv, [fin(VILLE)])

  def test_never_lets_the_registrant_stand_in_for_anyone(self) -> None:
    p, inv = policy(project_attesters={}, substitutes=[away(EVA, CILLA)]), invoice()
    assert rule_on_approval(p, "accrual", inv, [], CILLA) == refused("ATTEST_NOT_ALLOWED", "registrant")
    assert "stand_ins" not in attest_progress(p, "accrual", inv, [])

  def test_lets_nobody_stand_in_through_a_member_who_left(self) -> None:
    p = policy(project_attesters={}, substitutes=[away(EVA, BOSSE)])
    members = {EVA, VILLE, CILLA}
    assert rule_on_approval(p, "accrual", invoice(), [], BOSSE, members) == refused("ATTEST_NOT_ALLOWED", "not_member")
    assert "stand_ins" not in attest_progress(p, "accrual", invoice(), [], members)


def test_a_company_that_names_none_of_it_is_ruled_exactly_as_before() -> None:
  """Opt-in: the same rulings and progress, key for key, with the new fields empty or left out."""
  rng = random.Random(192)
  people = [EVA, VILLE, CILLA, PETRA, BOSSE]
  keys = {"required", "mode", "satisfied", "approved_by", "remaining", "eligible", "blocked", "amount_sek", "steps", "approvals_needed", "needs_covering"}
  for _ in range(400):
    before = {
      **NO_ATTEST_POLICY,
      "enabled": rng.random() < 0.9,
      "threshold_amount": rng.choice([None, D(1000), D(50000)]),
      "mode": rng.choice(["any", "all"]),
      "attesters": [i for i in people if rng.random() < 0.6],
      "preparer_may_attest": rng.random() < 0.3,
      "two_step_from_sek": rng.choice([None, D(0), D(20000)]),
    }
    empty = {**before, "pre_attesters": [], "project_attesters": {}, "substitutes": []}
    limits = {i: rng.choice([None, D(1000), D(30000)]) for i in people if rng.random() < 0.4}
    inv = invoice(rng.choice([None, ["P100"], [None]]), user_id=rng.choice(people), total=rng.choice([D(500), D(10000), D(40000)]))
    trail = [{"user_id": rng.choice(people), "decision": "approved" if rng.random() < 0.8 else "rejected", "decided_at": at()} for _ in range(rng.randrange(4))]
    members = {i for i in people if rng.random() < 0.8} if rng.random() < 0.5 else None
    progress = attest_progress(empty, "accrual", inv, trail, members, limits)
    assert progress == attest_progress(before, "accrual", inv, trail, members, limits)
    assert set(progress) == keys
    for actor in people:
      levels: dict[str, Any] = {"limits": limits, "via_key": rng.random() < 0.3, "key_ceiling": rng.choice([None, D(20000)])}
      ruling = rule_on_approval(empty, "accrual", inv, trail, actor, members, **levels)
      assert ruling == rule_on_approval(before, "accrual", inv, trail, actor, members, **levels)
      assert "stage" not in ruling
      assert "on_behalf_of" not in ruling
      assert rule_on_rejection(empty, "accrual", inv, actor, members) == rule_on_rejection(before, "accrual", inv, actor, members)
