"""Port of src/lib/salary/__tests__/avgift-tier.test.ts (3 cases)."""

from api.salary.avgift_tier import avgift_age_tier


class TestAvgiftAgeTier:
  def test_exempts_a_person_born_1937_or_earlier(self) -> None:
    assert avgift_age_tier("193712310000", 2026, 67) == "exempt"

  def test_reduces_from_the_year_the_person_has_turned_the_reduced_age_at_the_year_start(self) -> None:
    # Born 1959: 66 at 1 January 2026, 67 at 1 January 2027.
    assert avgift_age_tier("195906150000", 2026, 67) == "standard"
    assert avgift_age_tier("195906150000", 2027, 67) == "reduced"

  def test_reads_a_malformed_personnummer_as_standard(self) -> None:
    assert avgift_age_tier("ÅÅÅÅMMDDNNNN", 2026, 67) == "standard"
