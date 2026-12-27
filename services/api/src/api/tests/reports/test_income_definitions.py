"""Port of src/lib/reports/__tests__/income-definitions.test.ts: one definition of nettoomsättning, shared by the resultaträkning, the K2
iXBRL mapper and the INK2R mapping."""

import re

import pytest
from api.annual_report.ixbrl.k2_mapper import K2_RR_MAPPINGS
from api.reports.income_definitions import (
  AKTIVERAT_ARBETE_RANGES,
  INCOME_STATEMENT_DEFINITIONS,
  NETTOOMSATTNING_RANGES,
  OVRIGA_RORELSEINTAKTER_RANGES,
  AccountRange,
  in_account_ranges,
)
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS

LINES = [
  (NETTOOMSATTNING_RANGES, "3000", "3799", "Nettoomsattning", "7410"),
  (AKTIVERAT_ARBETE_RANGES, "3800", "3899", "AktiveratArbeteEgenRakning", "7412"),
  (OVRIGA_RORELSEINTAKTER_RANGES, "3900", "3999", "OvrigaRorelseintakter", "7413"),
]


@pytest.mark.parametrize(("ranges", "start", "end", "concept", "sru_code"), LINES)
def test_the_statutory_ranges_and_the_two_mappings_that_share_them(ranges: tuple[AccountRange, ...], start: str, end: str, concept: str, sru_code: str) -> None:
  assert ranges == (AccountRange(start, end),)
  [k2] = [mapping.ranges for mapping in K2_RR_MAPPINGS if mapping.concept == concept]
  assert k2 == ranges
  [ink2] = [mapping.account_ranges for mapping in INK2R_ACCOUNT_MAPPINGS if mapping.sru_code == sru_code]
  assert [(r.start, r.end, r.exclude) for r in ink2] == [(start, end, ())]


def test_the_three_lines_partition_class_3() -> None:
  hits = {n: sum(in_account_ranges(str(n), ranges) for ranges, *_ in LINES) for n in range(3000, 4000)}
  assert hits == dict.fromkeys(range(3000, 4000), 1)


def test_egna_uttag_is_nettoomsattning() -> None:
  assert in_account_ranges("3401", NETTOOMSATTNING_RANGES)


def test_states_the_basis_before_bokslut_instead_of_promising_the_filed_figures() -> None:
  assert next(iter(INCOME_STATEMENT_DEFINITIONS)) == "basis"
  basis, net_result = (INCOME_STATEMENT_DEFINITIONS[key]["definition"] for key in ("basis", "net_result"))
  assert "before bokslut" in basis
  assert "gnubok_preview_arsredovisning" in basis
  assert "före bokslutstransaktioner" in net_result
  assert not net_result.startswith("Årets resultat")


@pytest.mark.parametrize("figure", INCOME_STATEMENT_DEFINITIONS)
def test_describes_every_figure_with_accounts_and_a_definition(figure: str) -> None:
  described = INCOME_STATEMENT_DEFINITIONS[figure]
  assert re.fullmatch(r"\d{4}-\d{4}", described["accounts"])
  assert len(described["definition"]) > 10
