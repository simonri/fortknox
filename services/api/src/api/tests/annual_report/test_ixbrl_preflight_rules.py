"""The preflight of the iXBRL årsredovisning (src/lib/bokslut/ixbrl/__tests__/preflight-rules.test.ts)."""

from typing import Any

import pytest
from api.annual_report.ixbrl.validate.rules import PreflightResult, run_preflight_checks
from api.tests.annual_report.ixbrl_inputs import Input, amount, make_input, set_total

TODAY = "2026-06-10"


def run(ixbrl: Input) -> PreflightResult:
  return run_preflight_checks(ixbrl, TODAY)


def codes(ixbrl: Input) -> set[str]:
  return {issue["code"] for issue in run(ixbrl)["issues"]}


def changed(*path: str | int, to: Any) -> Input:
  """make_input with the value at `path` replaced."""
  ixbrl = make_input()
  target: Any = ixbrl
  for step in path[:-1]:
    target = target[step]
  target[path[-1]] = to
  return ixbrl


def without_comparatives() -> Input:
  ixbrl = make_input()
  for total in ("tillgangar", "arets_resultat"):
    set_total(ixbrl, total, getattr(ixbrl["totals"], total).current, previous=None)
  return ixbrl


def test_passes_the_happy_path_with_no_errors() -> None:
  result = run(make_input())
  assert result["errors"] == []
  assert result["ok"] is True


SIGNER = ("underskrifter", "signers", 0)
AGM = ("faststallelseintyg", "arsstamma_datum")


@pytest.mark.parametrize(
  ("path", "value", "code"),
  [
    (("company", "name"), "  ", "1020"),
    (("company", "org_number"), "12345", "1035"),
    (("forvaltningsberattelse", "allmant_om_verksamheten"), "", "1051"),
    (("underskrifter", "signers"), [], "1107"),
    ((*SIGNER, "last_name"), "", "1201"),
    ((*SIGNER, "signed_date"), "", "1214"),
    (AGM, None, "1103"),
    (("faststallelseintyg", "signer_last_name"), "", "1169"),
    (("period",), {"start": "2026-01-01", "end": "2026-12-31"}, "1015"),
    (("period",), {"start": "2024-01-01", "end": "2025-12-31"}, "1046"),
    (AGM, "2025-12-31", "1101"),
    (AGM, "2026-09-01", "1178"),
    ((*SIGNER, "signed_date"), "2025-12-30", "1114"),
    # The second signer signs on 2026-02-21.
    (AGM, "2026-02-20", "1183"),
  ],
)
def test_the_rule_that_refuses(path: tuple[str | int, ...], value: Any, code: str) -> None:
  assert code not in codes(make_input())
  assert code in {issue["code"] for issue in run(changed(*path, to=value))["errors"]}


def test_1214_an_unsigned_signature_request_blocks_filing() -> None:
  """build_input never fabricates a signing date: an unsigned request keeps signed_date None."""
  result = run(changed("underskrifter", "signers", 1, "signed_date", to=None))
  assert "1214" in {issue["code"] for issue in result["errors"]}
  assert result["ok"] is False


def test_1103_a_missing_agm_date_blocks_and_trips_no_date_order_rule() -> None:
  result = run(changed(*AGM, to=None))
  assert "1103" in {issue["code"] for issue in result["errors"]}
  assert result["ok"] is False
  assert {"1101", "1178"}.isdisjoint(issue["code"] for issue in result["issues"])


def test_1165_a_certificate_generated_before_the_agm_is_only_a_warning() -> None:
  result = run(changed("faststallelseintyg", "genererat_datum", to="2026-03-01"))  # the AGM is on 2026-03-15
  assert "1165" in {issue["code"] for issue in result["warnings"]}
  assert result["ok"] is True


def test_3005_an_unbalanced_balance_sheet_blocks() -> None:
  ixbrl = make_input()
  set_total(ixbrl, "tillgangar", 100)
  result = run(ixbrl)
  assert "3005" in {issue["code"] for issue in result["errors"]}
  assert result["ok"] is False


class TestComparisonFigures:
  def test_are_required_in_every_year_but_the_first(self) -> None:
    assert codes(without_comparatives()) >= {"3006", "3007"}
    assert {"3006", "3007"}.isdisjoint(codes({**without_comparatives(), "is_first_fiscal_year": True}))

  def test_name_the_missing_year_and_the_ways_to_record_it(self) -> None:
    ixbrl = {**without_comparatives(), "period": {"start": "2024-01-01", "end": "2024-12-31"}}
    messages = {issue["code"]: issue["message"] for issue in run(ixbrl)["issues"]}
    for code, statement in (("3006", "balansräkningen"), ("3007", "resultaträkningen")):
      for part in (statement, "slutar 2023-12-31", "SIE-fil", "bankrad daterad i det", "högst 18 månader"):
        assert part in messages[code]


class TestAcc2099:
  def test_an_unbooked_result_blocks(self) -> None:
    assert "ACC-2099" in codes(changed("br", "AretsResultatEgetKapital", to=amount(0)))

  def test_a_year_not_closed_yet_blocks_although_its_statements_tie(self) -> None:
    assert "ACC-2099" not in codes(make_input())
    assert "ACC-2099" in codes({**make_input(), "year_not_closed": True})


@pytest.mark.parametrize(
  ("disposition", "code"),
  [({"balanseras_i_ny_rakning": 1}, "ACC-DISP"), ({"summa": -5_000, "utdelning": 1_000, "balanseras_i_ny_rakning": -6_000}, "ACC-UTD")],
)
def test_the_resultatdisposition_is_consistent(disposition: dict[str, int], code: str) -> None:
  ixbrl = make_input()
  ixbrl["forvaltningsberattelse"]["resultatdisposition"] |= disposition
  assert code in codes(ixbrl)


def test_carries_mapper_warnings_as_warnings() -> None:
  result = run(changed("warnings", to=["Konto 9999 täcks inte av K2-mappningen"]))
  assert {"code": "ACC-WARN", "severity": "warn", "message": "Konto 9999 täcks inte av K2-mappningen"} in result["warnings"]
  assert result["ok"] is True
