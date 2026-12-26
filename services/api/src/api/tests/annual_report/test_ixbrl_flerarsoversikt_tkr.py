"""The flerårsöversikt in thousands of kronor, the year's choice, in the K2 and the K3 iXBRL document
(src/lib/bokslut/ixbrl/__tests__/flerarsoversikt-tkr.test.ts).

Bolagsverket's test criteria for digital filing (Testunderlag K2, taxonomy 2024-09-12) ask for "nettoomsättning i flerårsöversikten som
redovisas i tusentals kronor". The tagging is that of its K2 example 1: scale 3 and decimals -3 on an amount in tkr (TA §2.10.3), an exact
zero left a whole-krona zero. The resultaträkning tags the same concept and context in whole kronor, which TA §2.7.3 allows when the two
values correspond."""

from collections import defaultdict
from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.ixbrl.k2_mapper import ConceptAmount
from api.tests.annual_report.ixbrl_inputs import Fact, assert_well_formed, facts_of, generate, make_input, make_k3_input, numeric_facts, set_total

TKR = 'unitRef="SEK" decimals="-3" scale="3" format="ixt:numspacecomma"'
KRONOR = 'unitRef="SEK" decimals="0" scale="0" format="ixt:numspacecomma"'
RESULT = "ResultatEfterFinansiellaPoster"


def _xhtml(ixbrl: dict[str, Any], **choice: bool) -> str:
  ixbrl["forvaltningsberattelse"] |= choice
  return generate(ixbrl)["xhtml"]


def _overview(xhtml: str) -> str:
  start = xhtml.index("<th>Flerårsöversikt")
  return xhtml[start : xhtml.index("</table>", start)]


def _overview_fact(xhtml: str, name: str, context: str) -> Fact:
  [fact] = facts_of(_overview(xhtml), name, context)
  return fact


def _inconsistent_duplicates(xhtml: str) -> list[str]:
  """Facts of one concept and context whose values cannot all be true at once: each claims its value within its decimals (a tkr fact
  within 500 kr), and the claims must overlap (TA §2.7.3; XBRL duplicate facts are consistent when their rounding intervals intersect)."""
  groups: defaultdict[str, list[Fact]] = defaultdict(list)
  for fact in numeric_facts(xhtml):
    groups[f"{fact.name}@{fact.context}"].append(fact)
  return [
    f"{key}: {' vs '.join(f'{fact.value:f}' for fact in group)}"
    for key, group in groups.items()
    if max(fact.value - fact.slack for fact in group) > min(fact.value + fact.slack for fact in group)
  ]


def _with_year_figures(net: int, result: int) -> dict[str, Any]:
  """The fixture with the year's nettoomsättning and resultat efter finansiella poster set in the RR and the overview alike, in tkr. The
  resultaträkning still adds up, as the taxonomy's calculation linkbase asks: the operating rows close the gap between the two figures
  (övriga rörelseintäkter when the result needs more than the revenue gives, övriga externa kostnader when less), and the
  periodiseringsfond takes the change in the result, so what follows it stays the fixture's."""
  ixbrl = make_input()
  rr, totals = ixbrl["rr"], ixbrl["totals"]

  def add(concept: str, change: Decimal) -> None:
    current = rr.get(concept, ConceptAmount(Decimal(0)))
    rr[concept] = ConceptAmount(current.current + change, current.previous)

  income = totals.rorelseintakter.current - rr["Nettoomsattning"].current + net
  operating = result - totals.finansiella_poster.current
  gap = operating - (income - totals.rorelsekostnader.current)
  change = result - totals.resultat_efter_finansiella_poster.current
  add("Nettoomsattning", net - rr["Nettoomsattning"].current)
  add("OvrigaRorelseintakter", max(gap, Decimal(0)))
  add("OvrigaExternaKostnader", max(-gap, Decimal(0)))
  add("ForandringPeriodiseringsfond", -change)
  set_total(ixbrl, "rorelseintakter", income + max(gap, Decimal(0)))
  set_total(ixbrl, "rorelsekostnader", totals.rorelsekostnader.current + max(-gap, Decimal(0)))
  set_total(ixbrl, "rorelseresultat", operating)
  set_total(ixbrl, "resultat_efter_finansiella_poster", result)
  set_total(ixbrl, "bokslutsdispositioner", totals.bokslutsdispositioner.current - change)
  ixbrl["forvaltningsberattelse"]["flerarsoversikt"][0] |= {"nettoomsattning": net, "resultat_efter_finansiella_poster": result}
  ixbrl["forvaltningsberattelse"]["flerarsoversikt_tkr"] = True
  return ixbrl


class TestInKronor:
  def test_states_whole_kronor_and_says_so(self) -> None:
    xhtml = _xhtml(make_input())
    assert "<th>Flerårsöversikt (kr)</th>" in _overview(xhtml)
    assert 'scale="3"' not in _overview(xhtml)
    revenue = _overview_fact(xhtml, "Nettoomsattning", "period0")
    assert (revenue.shown, revenue.value) == ("1 000 000", 1_000_000)
    assert _overview_fact(xhtml, RESULT, "period0").shown == "151 340"

  def test_absent_and_off_are_the_same_document(self) -> None:
    assert _xhtml(make_input(), flerarsoversikt_tkr=False) == _xhtml(make_input())


@pytest.fixture(scope="module")
def xhtml() -> str:
  return _xhtml(make_input(), flerarsoversikt_tkr=True)


class TestInTkr:
  def test_says_tkr_in_the_heading_with_the_taxonomys_row_labels(self, xhtml: str) -> None:
    assert_well_formed(xhtml)
    table = _overview(xhtml)
    assert "Flerårsöversikt (kr)" not in table
    for heading in ("Flerårsöversikt (tkr)", "Nettoomsättning", "Resultat efter finansiella poster", "Soliditet (%)"):
      assert f"<th>{heading}</th>" in table

  def test_tags_nettoomsattning_as_bolagsverkets_example_does(self, xhtml: str) -> None:
    for context, shown in (("period0", "1 000"), ("period1", "500"), ("period2", "300")):
      assert f'<ix:nonFraction contextRef="{context}" name="se-gen-base:Nettoomsattning" {TKR}>{shown}</ix:nonFraction>' in _overview(xhtml)
    assert _overview_fact(xhtml, "Nettoomsattning", "period0").value == 1_000_000

  def test_tags_the_result_rounded(self, xhtml: str) -> None:
    for context, shown, value in (("period0", "151", 151_000), ("period1", "60", 60_000), ("period2", "25", 25_000)):
      fact = _overview_fact(xhtml, RESULT, context)
      assert (fact.shown, fact.value) == (shown, value)
      assert TKR in fact.attrs

  def test_leaves_soliditet_a_percentage(self, xhtml: str) -> None:
    [soliditet] = facts_of(_overview(xhtml), "Soliditet", "balans0")
    assert soliditet.shown == "64,5"
    assert 'unitRef="procent" decimals="3" scale="-2" format="ixt:numspacecomma"' in soliditet.attrs

  def test_leaves_the_statements_in_whole_kronor(self, xhtml: str) -> None:
    statements = xhtml.replace(_overview(xhtml), "")
    assert 'scale="3"' not in statements
    assert 'decimals="-3"' not in statements
    assert f'<ix:nonFraction contextRef="period0" name="se-gen-base:Nettoomsattning" {KRONOR}>1 000 000</ix:nonFraction>' in statements
    assert "Resultaträkning (kr)" in statements

  def test_agrees_with_the_resultatrakning(self, xhtml: str) -> None:
    """TA §2.7.3."""
    assert len(facts_of(xhtml, "Nettoomsattning", "period0")) == 2
    assert _inconsistent_duplicates(xhtml) == []


class TestRoundingZeroAndSign:
  @pytest.mark.parametrize(
    ("kronor", "shown"),
    # A half is rounded away from zero.
    [(2_650_400, "2 650"), (2_650_499, "2 650"), (2_650_500, "2 651"), (1_500, "2"), (500, "1"), (999_500, "1 000")],
  )
  def test_states_kronor_as_tkr(self, kronor: int, shown: str) -> None:
    xhtml = _xhtml(_with_year_figures(kronor, 151_340))
    fact = _overview_fact(xhtml, "Nettoomsattning", "period0")
    assert fact.shown == shown
    assert TKR in fact.attrs
    # Never more than 500 kr from the kronor fact of the resultaträkning.
    assert abs(fact.value - kronor) <= 500
    assert _inconsistent_duplicates(xhtml) == []

  def test_an_exact_zero_is_a_whole_krona_zero(self) -> None:
    xhtml = _xhtml(_with_year_figures(0, 151_340))
    fact = _overview_fact(xhtml, "Nettoomsattning", "period0")
    assert fact.shown == "0"
    assert KRONOR in fact.attrs
    assert "sign=" not in fact.attrs
    assert _inconsistent_duplicates(xhtml) == []

  @pytest.mark.parametrize("kronor", [499, 1, -499])
  def test_under_500_kr_prints_0_at_the_tkr_precision(self, kronor: int) -> None:
    """A whole-krona zero would contradict the resultaträkning."""
    xhtml = _xhtml(_with_year_figures(1_000_000, kronor))
    fact = _overview_fact(xhtml, RESULT, "period0")
    assert (fact.shown, fact.minus_shown) == ("0", False)
    assert TKR in fact.attrs
    assert "sign=" not in fact.attrs
    assert _inconsistent_duplicates(xhtml) == []

  @pytest.mark.parametrize(
    ("kronor", "shown", "value"),
    # A half is rounded away from zero on a loss too.
    [(-4_684, "5", -5_000), (-151_340, "151", -151_000), (-1_500, "2", -2_000), (-500, "1", -1_000)],
  )
  def test_a_loss_has_the_sign_attribute_and_a_minus(self, kronor: int, shown: str, value: int) -> None:
    xhtml = _xhtml(_with_year_figures(1_000_000, kronor))
    fact = _overview_fact(xhtml, RESULT, "period0")
    assert (fact.shown, fact.value, fact.minus_shown) == (shown, value, True)
    assert f'{TKR} sign="-"' in fact.attrs
    assert _inconsistent_duplicates(xhtml) == []

  def test_a_tkr_figure_that_does_not_correspond_is_caught(self) -> None:
    """The check itself: a tkr fact 1 000 kr off the resultaträkning is a conflict."""
    ixbrl = _with_year_figures(2_650_400, 151_340)
    ixbrl["forvaltningsberattelse"]["flerarsoversikt"][0]["nettoomsattning"] = 2_651_600
    assert _inconsistent_duplicates(_xhtml(ixbrl)) == ["Nettoomsattning@period0: 2652000 vs 2650400"]


class TestTheK3Document:
  def test_states_the_same_table_in_tkr(self) -> None:
    xhtml = _xhtml(make_k3_input(), flerarsoversikt_tkr=True)
    assert_well_formed(xhtml)
    table = _overview(xhtml)
    assert "<th>Flerårsöversikt (tkr)</th>" in table
    assert f'<ix:nonFraction contextRef="period0" name="se-gen-base:Nettoomsattning" {TKR}>1 000</ix:nonFraction>' in table
    assert 'scale="3"' not in xhtml.replace(table, "")
    assert _inconsistent_duplicates(xhtml) == []

  def test_states_kronor_without_the_choice(self) -> None:
    table = _overview(_xhtml(make_k3_input()))
    assert "<th>Flerårsöversikt (kr)</th>" in table
    assert 'scale="3"' not in table
