"""Port of src/lib/entitlements/__tests__/grant-coverage.test.ts (6 cases)."""

from datetime import UTC, datetime

from api.companies.grant_coverage import covered_by_agreement, grant_coverage, is_live_grant

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


def at(iso: str) -> datetime:
  return datetime.fromisoformat(iso)


class TestGrantCoverage:
  def test_reads_the_seeded_trial_as_covering_nothing_whatever_key_or_team_it_carries(self) -> None:
    assert grant_coverage({"capability_key": "ai", "source": "trial", "team_id": None}) == "trial"
    assert grant_coverage({"capability_key": "multi_user", "source": "trial", "team_id": "t1"}) == "trial"

  def test_reads_a_multi_user_grant_as_a_seat_never_as_the_paid_product(self) -> None:
    for source in ("manual", "comp", "stripe"):
      assert grant_coverage({"capability_key": "multi_user", "source": source, "team_id": None}) == "seat"

  def test_reads_a_stripe_grant_as_the_subscription_and_a_team_grant_as_the_byras(self) -> None:
    assert grant_coverage({"capability_key": "ai", "source": "stripe", "team_id": None}) == "subscription"
    assert grant_coverage({"capability_key": "ai", "source": "manual", "team_id": "t1"}) == "team"

  def test_reads_any_other_company_grant_given_by_hand_as_an_agreement(self) -> None:
    for source in ("manual", "comp", "connector"):
      assert grant_coverage({"capability_key": "ai", "source": source, "team_id": None}) == "agreement"
    assert grant_coverage({"capability_key": "ai", "source": "comp"}) == "agreement"


class TestIsLiveGrant:
  def test_holds_an_open_ended_grant_and_one_ending_later_not_one_that_ended(self) -> None:
    assert is_live_grant({"expires_at": None}, NOW) is True
    assert is_live_grant({"expires_at": at("2026-12-01T00:00:00+00:00")}, NOW) is True
    assert is_live_grant({"expires_at": at("2026-11-28T12:00:00+00:00")}, NOW) is False


class TestCoveredByAgreement:
  def test_needs_a_live_agreement_grant_trials_seats_stripe_team_and_ended_grants_do_not_count(self) -> None:
    rows = [
      {"capability_key": "ai", "source": "trial", "team_id": None, "expires_at": at("2026-12-28T00:00:00+00:00")},
      {"capability_key": "multi_user", "source": "comp", "team_id": None, "expires_at": None},
      {"capability_key": "ai", "source": "stripe", "team_id": None, "expires_at": None},
      {"capability_key": "ai", "source": "manual", "team_id": "t1", "expires_at": None},
      {"capability_key": "ai", "source": "manual", "team_id": None, "expires_at": at("2026-10-01T00:00:00+00:00")},
    ]
    assert covered_by_agreement(rows, NOW) is False
    assert covered_by_agreement([*rows, {"capability_key": "email_send", "source": "comp", "team_id": None, "expires_at": None}], NOW) is True
