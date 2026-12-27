"""The seams between the K3 iXBRL document and the report's K3 data (src/lib/bokslut/ixbrl/__tests__/k3-adapters.test.ts)."""

from dataclasses import replace
from decimal import Decimal
from typing import Any, Literal

import pytest
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.ixbrl.k3_adapters import (
  Framework,
  k3_balance_sheet_source,
  k3_cash_flow_from_statement,
  k3_cash_flow_from_summary,
  k3_cash_flow_input,
  k3_concept_amounts,
  k3_equity_from_closing_balances,
  k3_equity_from_specification,
  k3_equity_input,
  k3_forvaltningsberattelse_items,
)
from api.annual_report.ixbrl.taxonomy.registry import get_registry
from api.annual_report.ixbrl.types import K3CashFlowInput, K3CashFlowRow
from api.tests.annual_report.ixbrl_inputs import amount
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS

K3_CONCEPTS = get_registry("k3-ab-2021-10-31").concepts

BR = {
  "Aktiekapital": amount(25_000, 25_000),
  "BalanseratResultat": amount(100_000, 60_000),
  "AretsResultatEgetKapital": amount(120_000, 40_000),
}


def post(opening: str, closing: str, **movements: str) -> dict[str, Any]:
  return {
    "concept": "BalanseratResultat",
    "label": "Balanserat resultat",
    "bound": False,
    "opening": Decimal(opening),
    "closing": Decimal(closing),
    "movements": {kind: Decimal(moved) for kind, moved in movements.items()},
  }


def rows_by_key(cash_flow: K3CashFlowInput) -> dict[str, K3CashFlowRow]:
  return {row["key"]: row for row in cash_flow["rows"]}


def assert_concepts_in_the_registry(cash_flow: K3CashFlowInput) -> None:
  assert {row["concept"] for row in cash_flow["rows"] if row["concept"]} <= K3_CONCEPTS.keys()


class TestK3BalanceSheetPosts:
  @pytest.mark.parametrize(("presentation", "source"), [("k3", "k3_presentation"), (None, "k2_mapping")])
  def test_tells_a_k3_presentation_from_a_plain_k2_mapping(self, presentation: Literal["k3"] | None, source: str) -> None:
    assert k3_balance_sheet_source(replace(map_trial_balances_to_k2(CURRENT, PREVIOUS), presentation=presentation)) == source

  def test_renames_the_k2_names_the_k3_forms_do_not_use_adding_into_an_existing_k3_post(self) -> None:
    rr, br = k3_concept_amounts(
      {"OvrigaBokslutsdispositioner": amount(-1_000), "Nettoomsattning": amount(5, 4)},
      {
        "OvrigaObeskattadeReserver": amount(2_000, 1_000),
        "AndraObeskattadeReserver": amount(500),
        "ForskottImmateriellaAnlaggningstillgangar": amount(300, 0),
      },
    )
    assert rr == {"AndraBokslutsdispositioner": amount(-1_000), "Nettoomsattning": amount(5, 4)}
    assert br == {
      "AndraObeskattadeReserver": amount(2_500, 1_000),
      "PagaendeUtvecklingsarbetenForskottImmateriellaAnlaggningstillgangar": amount(300, 0),
    }
    assert rr.keys() | br.keys() <= K3_CONCEPTS.keys()


class TestEquitySpecification:
  def test_takes_the_ledger_specification_in_whole_kronor_closing_at_the_balance_sheet_figure(self) -> None:
    equity = k3_equity_from_specification(
      {
        "kinds": ["resultatdisposition", "arets_resultat", "okand"],
        "current": {"posts": [post("60000.4", "100000.4", resultatdisposition="39999.6", utdelning="-0.2")]},
      },
      BR,
    )
    assert equity["source"] == "ledger"
    assert equity["kinds"] == [
      {"kind": "resultatdisposition", "label": "Disposition enligt stämmans beslut"},
      {"kind": "arets_resultat", "label": "Årets resultat"},
      {"kind": "okand", "label": "okand"},
    ]
    assert equity["posts"] == [post("60000", "100000", resultatdisposition="40000", utdelning="0")]
    assert not equity["posts"][0]["movements"]["utdelning"].is_signed()

  def test_keeps_the_placement_and_maps_the_jamforelsear_to_last_years_balance_sheet(self) -> None:
    year = {"posts": [post("1", "2")]}
    separate = k3_equity_from_specification({"kinds": [], "placement": "separate_statement", "current": year, "previous": year}, BR)
    assert separate["placement"] == "separate_statement"
    assert separate["posts"][0]["closing"] == 100_000
    assert separate["previous"] is not None
    assert separate["previous"][0]["closing"] == 60_000
    in_report = k3_equity_from_specification({"kinds": [], "current": year}, BR)
    assert in_report["placement"] == "management_report"
    assert in_report["previous"] is None

  def test_falls_back_to_movements_read_off_the_balances(self) -> None:
    equity = k3_equity_from_closing_balances(
      BR | {"Aktiekapital": amount(50_000, 25_000), "BalanseratResultat": amount(90_000, 60_000), "Reservfond": amount(1_000, 0)}
    )
    assert equity["source"] == "closing_balances"
    assert equity["placement"] == "management_report"
    assert equity["previous"] is None
    assert {each["concept"]: each["movements"] for each in equity["posts"]} == {
      "Aktiekapital": {"nyemission": 25_000},
      "Reservfond": {"ovrigt": 1_000},
      "BalanseratResultat": {"resultatdisposition": 40_000, "utdelning": -10_000},
      "AretsResultatEgetKapital": {"resultatdisposition": -40_000, "arets_resultat": 120_000},
    }
    for each in equity["posts"]:
      assert each["opening"] + sum(each["movements"].values()) == each["closing"]

  def test_labels_the_rows_as_the_years_regelverk_prints_them(self) -> None:
    spec = {
      "kinds": [
        "resultatdisposition",
        "utdelning",
        "aktieagartillskott",
        "aterbetalt_tillskott",
        "fondemission",
        "uppskrivning",
        "omforing",
        "insatser_inbetalda",
      ],
      "current": {"posts": []},
    }

    def labels(*framework: Framework) -> list[str]:
      return [kind["label"] for kind in k3_equity_from_specification(spec, BR, *framework)["kinds"]]

    assert labels("k2") == [
      "Balanseras i ny räkning",
      "Vinstutdelning",
      "Erhållna aktieägartillskott",
      "Återbetalning av aktieägartillskott",
      "Fondemission",
      "Uppskrivning av anläggningstillgång",
      # No row of its own in the K2 taxonomy: the general label.
      "Omföring mellan poster i eget kapital",
      "Inbetalda insatser",
    ]
    assert labels() == labels("k3")
    assert labels("k3")[:4] == ["Disposition enligt stämmans beslut", "Utdelning", "Erhållna tillskott", "Återbetalda tillskott"]
    # The same source as the PDF's table, so the two documents name a row alike.
    assert k3_equity_input({"equity_specification": spec}, BR, "k2")["kinds"][0]["label"] == "Balanseras i ny räkning"

  @pytest.mark.parametrize(
    ("report", "source"),
    [
      ({"equity_specification": {"kinds": ["arets_resultat"], "current": {"posts": []}}}, "ledger"),
      ({}, "closing_balances"),
      ({"equity_specification": {"kinds": "x"}}, "closing_balances"),
      (None, "closing_balances"),
    ],
  )
  def test_uses_the_reports_specification_when_it_has_one_else_the_fallback(self, report: dict[str, Any] | None, source: str) -> None:
    assert k3_equity_input(report, BR)["source"] == source


class TestKassaflodesanalys:
  def test_maps_a_chapter_7_statement_line_by_line_every_concept_in_the_k3_registry(self) -> None:
    cash_flow = k3_cash_flow_from_statement(
      {
        "current": {
          "amounts": {"rorelseresultat": Decimal("100.4"), "erlagd_ranta": Decimal(-50), "likvida_medel_ub": Decimal(10)},
          "reconciliation": {"is_reconciled": True},
        },
        "previous": {"amounts": {"rorelseresultat": Decimal(80)}, "reconciliation": {"is_reconciled": False}},
      }
    )
    assert cash_flow["source"] == "chapter7"
    assert cash_flow["reconciled"] is False
    rows = rows_by_key(cash_flow)
    result, interest = rows["rorelseresultat"], rows["erlagd_ranta"]
    assert (result["current"], result["previous"], result["concept"]) == (100, 80, "Rorelseresultat")
    assert (interest["current"], interest["previous"]) == (-50, 0)
    assert rows["likvida_medel_ib"].get("instant") == "start"
    assert rows["likvida_medel_ub"].get("instant") == "end"
    assert_concepts_in_the_registry(cash_flow)

  def test_leaves_the_comparative_year_empty_when_the_statement_has_none(self) -> None:
    cash_flow = k3_cash_flow_from_statement({"current": {"amounts": {}, "reconciliation": {"is_reconciled": True}}, "previous": None})
    assert cash_flow["reconciled"] is True
    assert {row["previous"] for row in cash_flow["rows"]} == {None}

  def test_maps_the_summary_report_tagging_only_lines_with_a_matching_concept(self) -> None:
    cash_flow = k3_cash_flow_from_summary(
      {
        "lopande": {
          "resultat_efter_finansiella_poster": 1_000,
          "avskrivningar": 200,
          "ovriga_ej_kassaflodesposter": 0,
          "skatt_betald": -100,
          "delta_kortfristiga_fordringar": -50,
          "total": 1_050,
        },
        "investerings": {"forvarv_anlaggningar": -500, "total": -500},
        "finansierings": {"delta_lan": 100, "total": 100},
        "total_cash_flow": 650,
        "reconciliation": {"opening_cash_1xxx": 1_000, "closing_cash_1xxx": 1_650, "is_reconciled": True},
      }
    )
    assert cash_flow["source"] == "summary"
    rows = rows_by_key(cash_flow)
    acquired, borrowed, closing = rows["forvarv_anlaggningar"], rows["forandring_lan"], rows["likvida_medel_ub"]
    assert rows["kassaflode_fore_rorelsekapital"]["current"] == 1_100
    assert (acquired["concept"], acquired["current"]) == (None, -500)
    assert (borrowed["concept"], borrowed["current"]) == (None, 100)
    assert (closing["concept"], closing.get("instant"), closing["current"]) == ("LikvidaMedel", "end", 1_650)
    assert_concepts_in_the_registry(cash_flow)

  def test_reads_the_report_none_a_chapter_7_statement_or_the_summary(self) -> None:
    assert k3_cash_flow_input({}) is None
    assert k3_cash_flow_input({"kassaflodesanalys": None}) is None
    statement = {"current": {"amounts": {}, "reconciliation": {"is_reconciled": True}}, "previous": None}
    chapter7 = k3_cash_flow_input({"kassaflodesanalys": {"statement": statement}})
    summary = k3_cash_flow_input(
      {
        "kassaflodesanalys": {
          "lopande": {},
          "investerings": {},
          "finansierings": {},
          "total_cash_flow": 0,
          "reconciliation": {"opening_cash_1xxx": 0, "closing_cash_1xxx": 0, "is_reconciled": True},
        }
      }
    )
    assert chapter7 is not None
    assert chapter7["source"] == "chapter7"
    assert summary is not None
    assert summary["source"] == "summary"


def test_forvaltningsberattelse_items_keeps_the_well_formed_items_and_nothing_else() -> None:
  owners = {"concept": "UppgiftAgareMerAnTioProcentAndelarRoster", "heading": "Ägarförhållanden", "text": "Ägs av Moder AB."}
  assert k3_forvaltningsberattelse_items({}) == []
  assert k3_forvaltningsberattelse_items(
    {"k3_forvaltningsberattelse": [owners, {"heading": "Utan begrepp", "text": "Text."}, {"concept": "X", "heading": "Utan text"}, None]}
  ) == [owners, {"concept": None, "heading": "Utan begrepp", "text": "Text."}]
