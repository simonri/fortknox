"""Port of src/lib/supplier-invoices/__tests__/attest-policy.test.ts (32): who may attest a supplier invoice, what an
approval does, and when payment waits (ported early by purchasing.delta.02 with attest_policy.py)."""

from decimal import Decimal
from typing import Any

from api.supplier_invoices.attest_policy import (
  NO_ATTEST_POLICY,
  attest_levels_on,
  attest_progress,
  attest_steps_required,
  current_round,
  effective_attest_limit,
  eligible_attesters,
  invoice_needs_attest,
  invoice_total_sek,
  latest_rejection,
  limit_covers,
  may_attest_refusal,
  payment_waits_for_attest,
  rule_on_approval,
  rule_on_rejection,
)

ANNA, BO, CILLA, DAN = "anna", "bo", "cilla", "dan"
D = Decimal


def policy(**overrides: Any) -> dict[str, Any]:
  return {**NO_ATTEST_POLICY, "enabled": True, "attesters": [ANNA, BO], **overrides}


def invoice(**overrides: Any) -> dict[str, Any]:
  row = {"user_id": CILLA, "total": D(10000), "currency": "SEK", "total_sek": None, "exchange_rate": None, "is_credit_note": False, **overrides}
  return {key: D(str(value)) if key in ("total", "total_sek", "exchange_rate") and value is not None else value for key, value in row.items()}


def approval(user_id: str, decided_at: str = "2026-10-01T09:00:00Z") -> dict[str, Any]:
  return {"user_id": user_id, "decision": "approved", "decided_at": decided_at}


def rejection(user_id: str, decided_at: str = "2026-10-02T09:00:00Z", comment: str = "Fel belopp") -> dict[str, Any]:
  return {"user_id": user_id, "decision": "rejected", "decided_at": decided_at, "comment": comment}


def has(actual: dict[str, Any], **expected: Any) -> bool:
  """toMatchObject."""
  assert {key: actual.get(key) for key in expected} == expected
  return True


class TestInvoiceNeedsAttest:
  def test_needs_nothing_without_a_policy_or_with_the_policy_off(self) -> None:
    assert not invoice_needs_attest(NO_ATTEST_POLICY, "accrual", invoice())
    assert not invoice_needs_attest(policy(enabled=False), "accrual", invoice())

  def test_exempts_kontantmetoden_which_has_no_attest_step(self) -> None:
    assert not invoice_needs_attest(policy(), "cash", invoice())
    # A company without a setting reads as faktureringsmetoden, as on the pages.
    assert invoice_needs_attest(policy(), None, invoice())

  def test_never_asks_attest_of_a_credit_note(self) -> None:
    assert not invoice_needs_attest(policy(), "accrual", invoice(is_credit_note=True))

  def test_requires_attest_at_or_above_the_threshold_in_sek_and_for_every_invoice_without_one(self) -> None:
    assert invoice_needs_attest(policy(threshold_amount=None), "accrual", invoice(total=1))
    assert invoice_needs_attest(policy(threshold_amount=D(10000)), "accrual", invoice(total=10000))
    assert not invoice_needs_attest(policy(threshold_amount=D(10000)), "accrual", invoice(total="9999.99"))

  def test_judges_a_foreign_invoice_in_sek_and_fails_closed_without_a_rate(self) -> None:
    p = policy(threshold_amount=D(5000))
    assert not invoice_needs_attest(p, "accrual", invoice(currency="EUR", total=400, exchange_rate="11.5"))
    assert invoice_needs_attest(p, "accrual", invoice(currency="EUR", total=500, exchange_rate="11.5"))
    assert invoice_needs_attest(p, "accrual", invoice(currency="EUR", total=400, total_sek=6000))
    assert invoice_needs_attest(p, "accrual", invoice(currency="EUR", total=1))
    assert invoice_total_sek(invoice(currency="EUR", total=1)) is None


class TestWhoMayAttest:
  def test_lets_only_the_attesters_attest_and_not_the_registrant_unless_the_policy_allows_it(self) -> None:
    assert may_attest_refusal(policy(), invoice(), ANNA) is None
    assert may_attest_refusal(policy(), invoice(), CILLA) == "not_attester"
    assert may_attest_refusal(policy(), invoice(user_id=ANNA), ANNA) == "registrant"
    assert may_attest_refusal(policy(preparer_may_attest=True), invoice(user_id=ANNA), ANNA) is None

  def test_counts_only_attesters_still_active_in_the_company_and_leaves_out_the_registrant(self) -> None:
    assert eligible_attesters(policy(), invoice(user_id=ANNA)) == [BO]
    assert eligible_attesters(policy(), invoice(), {ANNA}) == [ANNA]
    assert eligible_attesters(policy(preparer_may_attest=True), invoice(user_id=ANNA)) == [ANNA, BO]


def test_starts_a_new_round_after_a_rejection() -> None:
  trail = [approval(ANNA), rejection(BO), approval(BO, "2026-10-03T09:00:00Z")]
  assert [row["user_id"] for row in current_round(trail)] == [BO]
  latest = latest_rejection(trail)
  assert latest is not None
  assert latest["comment"] == "Fel belopp"
  assert latest_rejection([approval(ANNA)]) is None


class TestAttestProgress:
  def test_any_one_approval_by_an_eligible_attester_satisfies_the_policy(self) -> None:
    progress = attest_progress(policy(), "accrual", invoice(), [approval(BO)])
    assert has(progress, required=True, satisfied=True, approved_by=[BO], remaining=[], blocked=False)

  def test_all_every_eligible_attester_must_approve_and_an_outsider_approval_does_not_count(self) -> None:
    p = policy(mode="all")
    one = attest_progress(p, "accrual", invoice(), [approval(ANNA), approval(CILLA, "2026-10-01T10:00:00Z")])
    assert has(one, satisfied=False, approved_by=[ANNA], remaining=[BO])
    both = attest_progress(p, "accrual", invoice(), [approval(ANNA), approval(BO, "2026-10-01T10:00:00Z")])
    assert has(both, satisfied=True, remaining=[])

  def test_all_without_the_registrant_the_others_are_everyone(self) -> None:
    assert has(attest_progress(policy(mode="all"), "accrual", invoice(user_id=ANNA), [approval(BO)]), satisfied=True, eligible=[BO])

  def test_is_blocked_when_the_only_attester_registered_the_invoice(self) -> None:
    progress = attest_progress(policy(attesters=[ANNA]), "accrual", invoice(user_id=ANNA), [])
    assert has(progress, required=True, satisfied=False, blocked=True, eligible=[])

  def test_a_rejection_voids_the_approvals_before_it(self) -> None:
    assert has(attest_progress(policy(), "accrual", invoice(), [approval(ANNA), rejection(BO)]), satisfied=False, approved_by=[])

  def test_says_nothing_is_required_when_the_policy_does_not_govern_the_invoice(self) -> None:
    assert has(attest_progress(policy(), "cash", invoice(), []), required=False, satisfied=False, remaining=[], blocked=False)


class TestRuleOnApproval:
  def test_is_unrestricted_where_the_policy_does_not_govern_the_invoice(self) -> None:
    assert rule_on_approval(NO_ATTEST_POLICY, "accrual", invoice(), [], CILLA) == {"kind": "unrestricted"}
    assert rule_on_approval(policy(threshold_amount=D(50000)), "accrual", invoice(), [], CILLA) == {"kind": "unrestricted"}

  def test_refuses_a_non_attester_the_registrant_a_former_member_and_a_second_approval_in_the_round(self) -> None:
    assert has(rule_on_approval(policy(), "accrual", invoice(), [], CILLA), code="ATTEST_NOT_ALLOWED", reason="not_attester")
    assert has(rule_on_approval(policy(), "accrual", invoice(user_id=ANNA), [], ANNA), code="ATTEST_NOT_ALLOWED", reason="registrant")
    assert has(rule_on_approval(policy(), "accrual", invoice(), [], ANNA, {BO}), code="ATTEST_NOT_ALLOWED", reason="not_member")
    again = rule_on_approval(policy(mode="all"), "accrual", invoice(), [approval(ANNA)], ANNA)
    assert again == {"kind": "refused", "code": "ATTEST_ALREADY_GIVEN"}

  def test_lets_an_attester_approve_again_after_a_rejection_restarted_the_round(self) -> None:
    ruling = rule_on_approval(policy(), "accrual", invoice(), [approval(ANNA), rejection(BO)], ANNA)
    assert ruling == {"kind": "record", "satisfies": True, "remaining_after": [], "step": 1, "limit_sek": None}

  def test_says_whether_the_approval_completes_the_policy(self) -> None:
    p = policy(mode="all")
    first = rule_on_approval(p, "accrual", invoice(), [], ANNA)
    assert first == {"kind": "record", "satisfies": False, "remaining_after": [BO], "step": 1, "limit_sek": None}
    second = rule_on_approval(p, "accrual", invoice(), [approval(ANNA)], BO)
    assert second == {"kind": "record", "satisfies": True, "remaining_after": [], "step": 2, "limit_sek": None}


# Anna the controller attests up to 50 000 kr, Bo the CEO without a limit, Dan up to 10 000 kr.
LIMITS: dict[str, Decimal | None] = {ANNA: D(50000), BO: None, DAN: D(10000)}


def three(**overrides: Any) -> dict[str, Any]:
  return policy(attesters=[ANNA, BO, DAN], **overrides)


def at(minute: int) -> str:
  return f"2026-10-01T09:{minute:02d}:00Z"


class TestLevels:
  """A limit per person, two attesters from an amount (#135)."""

  def test_reads_the_building_blocks_covering_steps_when_levels_are_on(self) -> None:
    assert limit_covers(None, None)
    assert limit_covers(D(50000), D(50000))
    assert not limit_covers(D(50000), D("50000.01"))
    assert not limit_covers(D(50000), None)
    assert attest_steps_required(three(), D(10) ** 9) == 1
    assert attest_steps_required(three(two_step_from_sek=D(100000)), D("99999.99")) == 1
    assert attest_steps_required(three(two_step_from_sek=D(100000)), D(100000)) == 2
    assert attest_steps_required(three(two_step_from_sek=D(100000)), None) == 2
    assert not attest_levels_on(three(), {})
    assert not attest_levels_on(three(), {ANNA: None})
    assert attest_levels_on(three(), LIMITS)
    assert attest_levels_on(three(two_step_from_sek=D(0)), {})
    # Only an attester's limit counts: a former attester's row turns nothing on.
    assert not attest_levels_on(policy(attesters=[BO]), LIMITS)

  def test_rounds_the_sek_total_to_the_ore(self) -> None:
    assert invoice_total_sek(invoice(currency="EUR", total="0.1", exchange_rate=3)) == D("0.3")
    assert invoice_total_sek(invoice(total="1.005")) == D("1.01")

  def test_one_step_a_covering_attester_attests_alone_one_whose_limit_does_not_cover_is_refused(self) -> None:
    inv = invoice(total=30000)
    alone = rule_on_approval(three(), "accrual", inv, [], ANNA, limits=LIMITS)
    assert alone == {"kind": "record", "satisfies": True, "remaining_after": [], "step": 1, "limit_sek": 50000}
    refused = rule_on_approval(three(), "accrual", inv, [], DAN, limits=LIMITS)
    assert refused == {"kind": "refused", "code": "ATTEST_LIMIT_EXCEEDED", "reason": "limit", "limit_sek": 10000, "amount_sek": 30000}
    # Who is still needed: those who cover it.
    progress = attest_progress(three(), "accrual", inv, [], None, LIMITS)
    assert has(progress, steps=1, remaining=[ANNA, BO], approvals_needed=1, needs_covering=True, blocked=False)

  def test_without_limits_the_rules_are_what_they_were(self) -> None:
    assert has(rule_on_approval(three(), "accrual", invoice(total=10_000_000), [], DAN), kind="record", satisfies=True)

  def test_two_steps_someone_without_a_covering_limit_first_then_someone_with_one(self) -> None:
    q, inv = three(two_step_from_sek=D(50000)), invoice(total=80000)
    # Anna does not cover 80 000 kr: her approval leaves a covering one to give, Bo's.
    first = rule_on_approval(q, "accrual", inv, [], ANNA, limits=LIMITS)
    assert first == {"kind": "record", "satisfies": False, "remaining_after": [BO], "step": 1, "limit_sek": 50000}
    trail = [approval(ANNA, at(1))]
    assert has(attest_progress(q, "accrual", inv, trail, None, LIMITS), approvals_needed=1, needs_covering=True, remaining=[BO])
    # Dan cannot be the second: neither of them covers it.
    assert has(rule_on_approval(q, "accrual", inv, trail, DAN, limits=LIMITS), code="ATTEST_LIMIT_EXCEEDED", reason="limit")
    assert rule_on_approval(q, "accrual", inv, trail, ANNA, limits=LIMITS) == {"kind": "refused", "code": "ATTEST_ALREADY_GIVEN"}
    second = rule_on_approval(q, "accrual", inv, trail, BO, limits=LIMITS)
    assert second == {"kind": "record", "satisfies": True, "remaining_after": [], "step": 2, "limit_sek": None}

  def test_two_steps_no_fixed_order_the_covering_approval_first_then_anyone(self) -> None:
    q, inv = three(two_step_from_sek=D(50000)), invoice(total=80000)
    first = rule_on_approval(q, "accrual", inv, [], BO, limits=LIMITS)
    assert first == {"kind": "record", "satisfies": False, "remaining_after": [ANNA, DAN], "step": 1, "limit_sek": None}
    trail = [approval(BO, at(1))]
    assert has(attest_progress(q, "accrual", inv, trail, None, LIMITS), approvals_needed=1, needs_covering=False, remaining=[ANNA, DAN])
    assert has(rule_on_approval(q, "accrual", inv, trail, DAN, limits=LIMITS), kind="record", satisfies=True, step=2)

  def test_below_the_two_step_amount_is_one_step_at_the_amount_it_is_two(self) -> None:
    q = three(two_step_from_sek=D(50000))
    assert has(rule_on_approval(q, "accrual", invoice(total="49999.99"), [], ANNA, limits=LIMITS), satisfies=True)
    assert has(rule_on_approval(q, "accrual", invoice(total=50000), [], ANNA, limits=LIMITS), satisfies=False)

  def test_a_rejection_starts_the_round_over_levels_included(self) -> None:
    trail = [approval(ANNA, at(1)), rejection(BO, at(2))]
    ruling = rule_on_approval(three(two_step_from_sek=D(50000)), "accrual", invoice(total=80000), trail, DAN, limits=LIMITS)
    assert has(ruling, kind="record", satisfies=False, step=1)

  def test_is_blocked_when_nobody_covers_the_amount_or_there_are_fewer_attesters_than_steps(self) -> None:
    capped: dict[str, Decimal | None] = {ANNA: D(50000), BO: D(50000)}
    assert has(attest_progress(policy(), "accrual", invoice(total=80000), [], None, capped), blocked=True)
    q = policy(attesters=[BO, ANNA], two_step_from_sek=D(0))
    assert has(attest_progress(q, "accrual", invoice(user_id=ANNA), [], None, LIMITS), blocked=True, eligible=[BO], steps=2)

  def test_mode_all_every_attester_approves_whatever_their_limit_and_one_must_cover_the_amount(self) -> None:
    q, inv = three(mode="all"), invoice(total=80000)
    assert has(rule_on_approval(q, "accrual", inv, [], DAN, limits=LIMITS), kind="record", satisfies=False)
    both = [approval(ANNA, at(1)), approval(DAN, at(2))]
    assert has(rule_on_approval(q, "accrual", inv, both, BO, limits=LIMITS), kind="record", satisfies=True, step=3)
    nobody: dict[str, Decimal | None] = {ANNA: D(1), BO: D(1), DAN: D(1)}
    assert has(rule_on_approval(q, "accrual", inv, both, BO, limits=nobody), kind="record", satisfies=False)

  def test_a_foreign_invoice_without_a_rate_is_covered_only_by_no_limit_and_needs_two_from_any_two_step_amount(self) -> None:
    inv = invoice(currency="EUR", total=100)
    progress = attest_progress(three(two_step_from_sek=D(10) ** 9), "accrual", inv, [], None, LIMITS)
    assert has(progress, amount_sek=None, steps=2, remaining=[ANNA, BO, DAN])
    assert has(rule_on_approval(three(), "accrual", inv, [], ANNA, limits=LIMITS), code="ATTEST_LIMIT_EXCEEDED", amount_sek=None)

  def test_through_a_key_with_levels_on_the_lower_of_the_limit_and_the_key_ceiling_caps_the_attest(self) -> None:
    inv = invoice(total=30000)
    assert effective_attest_limit(three(), BO, limits=LIMITS, via_key=True, key_ceiling=D(20000)) == 20000
    assert effective_attest_limit(three(), ANNA, limits=LIMITS, via_key=True, key_ceiling=D(80000)) == 50000
    assert effective_attest_limit(three(), BO, limits=LIMITS, via_key=True, key_ceiling=None) is None
    refused = rule_on_approval(three(), "accrual", inv, [], BO, limits=LIMITS, via_key=True, key_ceiling=D(20000))
    assert refused == {"kind": "refused", "code": "ATTEST_LIMIT_EXCEEDED", "reason": "key_limit", "limit_sek": 20000, "amount_sek": 30000}
    allowed = rule_on_approval(three(), "accrual", inv, [], BO, limits=LIMITS, via_key=True, key_ceiling=D(40000))
    assert has(allowed, kind="record", limit_sek=40000)
    # Through a key no step above the person's own limit is given, not even toward two steps.
    capped = rule_on_approval(three(two_step_from_sek=D(50000)), "accrual", invoice(total=80000), [], ANNA, limits=LIMITS, via_key=True)
    assert has(capped, reason="key_limit", limit_sek=50000)
    # Without levels the key's ceiling is not the attest rules' business.
    assert has(rule_on_approval(three(), "accrual", inv, [], BO, via_key=True, key_ceiling=D(1)), kind="record", satisfies=True)


def test_lets_whoever_may_approve_reject() -> None:
  assert rule_on_rejection(NO_ATTEST_POLICY, "accrual", invoice(), CILLA) == {"kind": "unrestricted"}
  assert rule_on_rejection(policy(), "accrual", invoice(), ANNA) == {"kind": "record"}
  assert has(rule_on_rejection(policy(), "accrual", invoice(), CILLA), code="ATTEST_NOT_ALLOWED")
  assert has(rule_on_rejection(policy(), "accrual", invoice(user_id=ANNA), ANNA), reason="registrant")


def test_payment_waits_only_while_the_policy_requires_attest_and_approved_at_is_unset() -> None:
  assert payment_waits_for_attest(policy(), "accrual", invoice(approved_at=None))
  assert not payment_waits_for_attest(policy(), "accrual", invoice(approved_at="2026-10-01T09:00:00Z"))
  assert not payment_waits_for_attest(policy(enabled=False), "accrual", invoice(approved_at=None))
  assert not payment_waits_for_attest(policy(), "cash", invoice(approved_at=None))
