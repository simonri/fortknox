"""bookkeeping.api.17 part 2 against Node (docs/port/tools/parity/record_bookkeeping_api17_part2.py): why a link was
made (link-basis.ts), a posting's rule version (mapping-version.ts) and the year-end close's business events."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import link_basis, mapping_version, year_end_business_events
from api.bookkeeping.link_basis import LinkScope
from api.settings import settings


def exact(value: Any) -> Any:
  """The evidence's score is a JSON number, not money: the port keeps a float, compared here by its digits."""
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {key: exact(item) for key, item in value.items()}
  return value


@pytest.fixture(autouse=True)
def _build_without_a_commit_id(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RELEASE", "")


@pytest.fixture
def check(parity_fixture: Any, assert_parity: Any) -> Callable[[Callable[..., Any], str], None]:
  def run(port: Callable[..., Any], name: str) -> None:
    assert_parity(lambda *args: exact(port(*args)), parity_fixture(f"bookkeeping/api17_{name}.expected.json.gz"))

  return run


type Check = Callable[[Callable[..., Any], str], None]


class TestLinkBasis:
  def test_resolve_link_basis_matches_ts_for_every_door_scope_and_evidence(self, check: Check) -> None:
    check(
      lambda door, evidence, scope: link_basis.resolve_link_basis(door, evidence, LinkScope(scope["pendingOperationId"], scope.get("actorType"))),
      "resolve_link_basis",
    )

  def test_clean_evidence_matches_ts(self, check: Check) -> None:
    check(link_basis.clean_evidence, "clean_evidence")

  def test_read_link_basis_matches_ts(self, check: Check) -> None:
    def port(row: dict[str, Any] | None) -> dict[str, Any]:
      read = link_basis.read_link_basis(row)
      return {"basis": read.basis, "evidence": read.evidence}

    check(port, "read_link_basis")

  def test_link_basis_for_reconciliation_method_matches_ts(self, check: Check) -> None:
    check(link_basis.link_basis_for_reconciliation_method, "reconciliation_method")


class TestMappingVersion:
  def test_names_every_rule_source_and_its_version_as_ts(self, check: Check) -> None:
    check(mapping_version.mapping_version, "mapping_version")

  def test_covers_every_source(self, parity_fixture: Any) -> None:
    recorded = {case.args[0] for case in parity_fixture("bookkeeping/api17_mapping_version.expected.json.gz").cases}
    assert set(mapping_version.MAPPING_SOURCES) == recorded

  def test_names_the_build_when_no_rubric_version_is_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "RELEASE", "a38016f12abcdef0")
    assert mapping_version.mapping_version("category") == "se.category-mapping@a38016f12abc"


class TestYearEndBusinessEvents:
  def test_posting_evidence_matches_ts(self, check: Check) -> None:
    check(year_end_business_events.posting_evidence, "posting_evidence")
    assert year_end_business_events.posting_evidence(None) == {"evidence": {}, "pendingOperationId": None}

  def test_system_derived_link_basis_matches_ts(self, check: Check) -> None:
    check(year_end_business_events.system_derived_link_basis, "system_derived_link_basis")
    assert year_end_business_events.system_derived_link_basis(None) == {"link_basis": "system_derived", "link_evidence": None}

  def test_the_bokslutsverifikation_matches_ts(self, check: Check) -> None:
    check(
      lambda a: year_end_business_events.year_end_closing_business_event(
        fiscal_period_id=a["fiscalPeriodId"], period_end=a["periodEnd"], net_result=a["netResult"], link_basis=a.get("linkBasis")
      ),
      "year_end_closing_event",
    )

  def test_the_ingaende_balans_matches_ts(self, check: Check) -> None:
    check(
      lambda a: year_end_business_events.opening_balance_business_event(
        event_id=a["id"], fiscal_period_id=a["fiscalPeriodId"], period_start=a["periodStart"], link_basis=a.get("linkBasis")
      ),
      "opening_balance_event",
    )

  def test_the_omforing_matches_ts(self, check: Check) -> None:
    check(
      lambda a: year_end_business_events.result_appropriation_business_event(
        fiscal_period_id=a["fiscalPeriodId"], period_start=a["periodStart"], amount=a["amount"], link_basis=a.get("linkBasis")
      ),
      "result_appropriation_event",
    )

  def test_a_kontantmetod_carry_matches_ts(self, check: Check) -> None:
    check(
      lambda a: year_end_business_events.kontantmetod_cutoff_business_event(
        fiscal_period_id=a["fiscalPeriodId"],
        occurred_on=a["occurredOn"],
        amount=a["amount"],
        tax_amounts=a["taxAmounts"],
        manual_lines=a.get("manualLines", False),
        link_basis=a.get("linkBasis"),
      ),
      "kontantmetod_cutoff_event",
    )

  def test_a_storno_of_the_close_matches_ts(self, check: Check) -> None:
    check(
      lambda a: year_end_business_events.year_end_storno_business_event(
        fiscal_period_id=a["fiscalPeriodId"], occurred_on=a["occurredOn"], link_basis=a["linkBasis"]
      ),
      "year_end_storno_event",
    )
