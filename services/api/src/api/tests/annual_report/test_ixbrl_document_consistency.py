"""Mechanical guards for TA §2.7.3 (repeated facts must be value-identical: Bolagsverket rejects inconsistent duplicates) and TA §3.2
(valid XHTML with only the five XML escape entities) (src/lib/bokslut/ixbrl/__tests__/document-consistency.test.ts)."""

from collections import defaultdict
from dataclasses import replace
from decimal import Decimal
from typing import Any

from api.tests.annual_report.ixbrl_inputs import amount, assert_well_formed, generate, make_input, numeric_facts


def _assert_no_conflicting_duplicates(ixbrl: dict[str, Any]) -> None:
  values: defaultdict[tuple[str, str], set[Decimal]] = defaultdict(set)
  for fact in numeric_facts(generate(ixbrl)["xhtml"]):
    values[fact.name, fact.context].add(fact.value)
  assert values
  assert {key: each for key, each in values.items() if len(each) > 1} == {}


class TestDuplicateFacts:
  def test_every_repeated_fact_has_one_value(self) -> None:
    _assert_no_conflicting_duplicates(make_input())

  def test_with_a_proposed_dividend(self) -> None:
    ixbrl = make_input()
    ixbrl["forvaltningsberattelse"]["resultatdisposition"] |= {"utdelning": 50_000, "balanseras_i_ny_rakning": 170_000}
    ixbrl["forvaltningsberattelse"]["eget_kapital"]["utdelning"] = 50_000
    _assert_no_conflicting_duplicates(ixbrl)

  def test_with_fri_overkursfond(self) -> None:
    ixbrl = make_input()
    ixbrl["br"]["Overkursfond"] = amount(50_000, 50_000)
    # FrittEgetKapital is tagged both as the BR subtotal and as the disposition's Summa: one source, as build_input has it.
    ixbrl["totals"] = replace(ixbrl["totals"], fritt_eget_kapital=amount(270_000, 150_000))
    ixbrl["forvaltningsberattelse"]["resultatdisposition"] |= {"overkursfond": 50_000, "summa": 270_000, "balanseras_i_ny_rakning": 270_000}
    _assert_no_conflicting_duplicates(ixbrl)


def test_text_with_markup_characters_is_escaped() -> None:
  ixbrl = make_input()
  ixbrl["company"]["name"] = 'Müller & Söner <Test> "AB"'
  ixbrl["forvaltningsberattelse"]["allmant_om_verksamheten"] = 'Handel med <komponenter> & "specialverktyg" där 1 < 2.'
  ixbrl["noter"].append({"number": 4, "title": 'Övrigt & "annat" <viktigt>', "body": 'Villkor: a < b & c > d, citerat som "fritt".'})
  xhtml = generate(ixbrl)["xhtml"]
  assert_well_formed(xhtml)
  assert 'Müller &amp; Söner &lt;Test&gt; "AB"' in xhtml
  assert "<komponenter>" not in xhtml
