"""The K3 disclosure matrix (src/lib/bokslut/arsredovisning/disclosures/__tests__/disclosures.test.ts)."""

from dataclasses import replace
from typing import Any

import pytest
from api.annual_report.disclosures.evaluation import (
  DISCLOSURE_REQUIREMENTS,
  disclosure_issues,
  evaluate_disclosures,
  evaluate_requirement,
  normalize_disclosure_answers,
  requirements_for,
)
from api.annual_report.disclosures.facts import DeferredTaxInBooks, DisclosureFacts, collect_disclosure_facts, temporary_difference_signals
from api.annual_report.disclosures.types import DisclosureAnswer, DisclosureContext, DisclosureEvaluation, DisclosureRequirement

PLAIN = DisclosureFacts(public_company=False)
CONTEXT = DisclosureContext(framework="k3", size="smaller", facts=PLAIN, first_year="not_first")
EVENTS, CONTRACTS = "not.handelser_efter_balansdagen", "pr.intakter_uppdrag"
DEGREE = "Graden fastställs utifrån nedlagda kostnader."


def requirement(id_: str) -> DisclosureRequirement:
  return next(r for r in DISCLOSURE_REQUIREMENTS if r.id == id_)


def evaluate(id_: str, answer: DisclosureAnswer | None = None, *, first_year: Any = "not_first", **facts: Any) -> DisclosureEvaluation:
  context = replace(CONTEXT, facts=replace(PLAIN, **facts), answers={id_: answer} if answer else {}, first_year=first_year)
  return evaluate_requirement(requirement(id_), context)


def contracts(answer: DisclosureAnswer | None = None) -> DisclosureEvaluation:
  return evaluate(CONTRACTS, answer, contracts_in_progress=12_000)


class TestTheK3DisclosureMatrix:
  def test_has_unique_ids_a_code_and_a_source_on_every_requirement(self) -> None:
    assert len({r.id for r in DISCLOSURE_REQUIREMENTS}) == len(DISCLOSURE_REQUIREMENTS) > 0
    for r in DISCLOSURE_REQUIREMENTS:
      assert r.code.startswith("AR-")
      assert r.sources
      assert "k3" in r.frameworks

  def test_never_applies_to_a_k2_report(self) -> None:
    assert requirements_for("k2", "smaller") == []

  def test_leaves_the_related_party_note_to_a_mindre_publikt_aktiebolag(self) -> None:
    assert requirement("not.narstaende_publikt").sizes == ("smaller",)
    assert evaluate("not.narstaende_publikt")["status"] == "not_applicable"
    assert evaluate("not.narstaende_publikt", public_company=True)["status"] == "missing"

  def test_asks_an_unanswered_question_and_never_treats_it_as_a_no(self) -> None:
    e = evaluate(EVENTS)
    assert (e["status"], e["code"], e["content"]) == ("missing", "AR-K3-NOTE-EVENTS-AFTER", None)
    assert evaluate(EVENTS, {"text": "En fastighet."})["status"] == "missing"

  def test_prints_the_stated_none_text_when_the_user_answers_that_nothing_happened(self) -> None:
    e = evaluate(EVENTS, {"applies": False})
    assert (e["status"], e["content"]) == ("met", "Inga väsentliga händelser har inträffat efter räkenskapsårets slut.")

  def test_needs_the_text_once_the_user_says_a_requirement_applies(self) -> None:
    assert evaluate(EVENTS, {"applies": True})["status"] == "missing"
    e = evaluate(EVENTS, {"applies": True, "text": "Bolaget förvärvade en fastighet i februari."})
    assert (e["status"], e["content"]) == ("met", "Bolaget förvärvade en fastighet i februari.")

  def test_asks_for_typed_text_when_the_chosen_option_prints_none_of_its_own(self) -> None:
    assert contracts()["status"] == "missing"
    assert contracts({"choice": "successiv"})["status"] == "missing"
    described = contracts({"choice": "successiv", "text": DEGREE})
    assert described["status"] == "met"
    assert DEGREE in (described["content"] or "")
    assert contracts({"choice": "fardigstallande"})["status"] == "met"

  def test_names_each_pagaende_uppdrag_choice_as_k3_names_the_method_it_prints(self) -> None:
    """K3 names its two methods successiv vinstavräkning (23.17-23.27) and, for a juridisk person, färdigställandemetoden
    (23.31-23.37); huvudregeln and alternativregeln are K2's names (6.15-6.25)."""
    choices = requirement(CONTRACTS).choices
    assert [(c.value, c.label) for c in choices] == [("successiv", "Successiv vinstavräkning"), ("fardigstallande", "Färdigställandemetoden")]
    successiv = contracts({"choice": "successiv", "text": DEGREE})["content"] or ""
    assert "enligt successiv vinstavräkning, i takt med färdigställandegraden" in successiv
    assert "färdigställandemetod" not in successiv
    fardigstallande = contracts({"choice": "fardigstallande"})["content"] or ""
    assert "enligt färdigställandemetoden (K3 punkt 23.31)" in fardigstallande
    assert "när uppdraget i allt väsentligt har slutförts" in fardigstallande
    assert "successiv vinstavräkning" not in fardigstallande
    for choice in choices:
      printed = f"{choice.label} {choice.text or ''}".lower()
      assert "alternativregel" not in printed
      assert "huvudregel" not in printed

  @pytest.mark.parametrize("choice", ["alternativregeln", "fardigstallandemetoden"])
  def test_asks_again_when_the_stored_answer_is_one_of_the_old_mislabelled_choices(self, choice: str) -> None:
    assert contracts({"choice": choice, "text": DEGREE})["status"] == "missing"

  @pytest.mark.parametrize("id_", ["pr.varulager", "pr.goodwill", "fb.egna_aktier"])
  def test_is_not_applicable_when_the_books_hold_nothing_it_concerns(self, id_: str) -> None:
    assert evaluate(id_)["status"] == "not_applicable"

  def test_applies_from_a_fact_in_the_books_with_the_hint(self) -> None:
    e = evaluate("not.rattelse", equity_kinds=("rattelse_av_fel",))
    assert e["applicability"] == "applies"
    assert "rättats" in (e["hint"] or "")

  def test_takes_the_development_model_from_the_books_when_a_later_phase_feeds_it(self) -> None:
    e = evaluate("pr.utveckling", development_model="kostnadsforingsmodellen")
    assert e["status"] == "met"
    assert "kostnadsföringsmodellen" in (e["content"] or "")

  def test_fails_closed_on_what_accounted_does_not_support_whatever_the_answer(self) -> None:
    unclassified = {"journal_entry_id": "e1", "voucher": "A12", "entry_date": "2026-03-01", "description": None, "amount": -5000}
    evaluated = [
      evaluate("not.verkligt_varde", fair_value_reserve=True),
      evaluate("fb.fortlevnad", {"choice": "tillampas_inte"}),
      evaluate("fb.eget_kapital", equity_unclassified=({**unclassified, "concepts": ["BalanseratResultat"]},)),
    ]
    assert [(e["status"], e["code"]) for e in evaluated] == [
      ("unsupported", "AR-K3-FAIR-VALUE-UNSUPPORTED"),
      ("unsupported", "AR-K3-GOING-CONCERN-UNSUPPORTED"),
      ("unsupported", "AR-K3-EQUITY-UNCLASSIFIED"),
    ]

  def test_blocks_fixed_assets_in_the_ledger_that_the_register_cannot_roll_forward(self) -> None:
    id_ = "not.anlaggningstillgangar"
    assert evaluate(id_)["status"] == "not_applicable"
    missing = evaluate(id_, fixed_assets_in_ledger=True)
    assert missing["status"] == "missing"
    assert "anläggningsregistret" in (missing["message"] or "")
    assert evaluate(id_, fixed_assets_in_ledger=True, fixed_asset_note_from_register=True)["status"] == "met"

  def test_treats_a_requirement_met_by_an_existing_field_as_met_without_asking(self) -> None:
    e = evaluate("fb.verksamhet")
    assert e["status"] == "met"
    assert "description" in (e["existing"] or "")

  def test_prints_the_first_year_note_for_a_new_company_only(self) -> None:
    assert evaluate("not.forsta_k3_aret")["status"] == "not_applicable"
    e = evaluate("not.forsta_k3_aret", first_year="new_company")
    assert e["status"] == "met"
    assert "första gången" in (e["content"] or "")
    assert "35.21-35.30" in (e["content"] or "")

  def test_asks_a_publikt_aktiebolag_only_about_the_mtf_prospectus_note(self) -> None:
    assert evaluate("not.mtf_prospekt")["status"] == "not_applicable"
    assert evaluate("not.mtf_prospekt", public_company=True)["status"] == "missing"

  def test_reports_one_blocking_issue_per_open_requirement_in_the_section_it_is_fixed_in(self) -> None:
    evaluations = evaluate_disclosures(CONTEXT)
    issues = disclosure_issues(evaluations)
    assert len(issues) == sum(e["status"] in ("missing", "unsupported") for e in evaluations)
    assert {issue["severity"] for issue in issues} == {"error"}
    sections = {issue["code"]: issue["section"] for issue in issues}
    assert (sections["AR-K3-FB-MAJOR-OWNERS"], sections["AR-K3-NOTE-EVENTS-AFTER"]) == ("management_report", "notes")

  def test_is_met_in_full_by_a_complete_set_of_answers_for_a_plain_company(self) -> None:
    answers: dict[str, DisclosureAnswer] = {}
    for e in evaluate_disclosures(CONTEXT):
      if e["status"] == "missing":
        answers[e["id"]] = {"applies": False}
        if e["producer"] == "confirmed":
          answers[e["id"]]["confirmed"] = True
        elif e["choices"]:
          answers[e["id"]]["choice"] = e["choices"][0]["value"]
    assert answers
    assert disclosure_issues(evaluate_disclosures(replace(CONTEXT, answers=answers))) == []


class TestNormalizeDisclosureAnswers:
  def test_keeps_known_ids_and_the_four_answer_fields_only(self) -> None:
    stored = {
      EVENTS: {"applies": True, "text": "Text", "extra": 1},
      "okand.fraga": {"applies": True},
      "fb.agare": {"text": "   "},
      "fb.fortlevnad": {"choice": "tillampas", "confirmed": "yes"},
    }
    assert normalize_disclosure_answers(stored) == {EVENTS: {"applies": True, "text": "Text"}, "fb.fortlevnad": {"choice": "tillampas"}}
    assert normalize_disclosure_answers(None) == {}
    assert normalize_disclosure_answers(["x"]) == {}


def _row(account: str, closing: int, period: int = 0) -> dict[str, Any]:
  return {"account_number": account, "period_debit": period, "closing_debit": max(closing, 0), "closing_credit": max(-closing, 0)}


class TestCollectDisclosureFacts:
  def test_reads_the_balances_the_requirements_key_on(self) -> None:
    rows = [_row("1070", 50_000), _row("1460", 1200), _row("1470", 300), _row("2094", 0, 100), _row("1310", 1000), _row("1370", 400)]
    facts = collect_disclosure_facts(
      tb_full_rows=rows,
      assets=[{"category": "building", "disposed_at": None}],
      equity_specification=None,
      equity_below_half_share_capital=False,
      public_company=None,
      fixed_asset_note_from_register=False,
    )
    assert (facts.goodwill, facts.inventory, facts.contracts_in_progress) == (50_000, 1200, 300)
    assert (facts.own_shares, facts.financial_fixed_assets, facts.building_assets) == (True, True, True)
    assert facts.deferred_tax_in_books.asset == 400

  def test_splits_booked_deferred_tax_from_the_hints_for_the_profile_question(self) -> None:
    signals = temporary_difference_signals(replace(PLAIN, deferred_tax_in_books=DeferredTaxInBooks(0, 12_000, 1), building_assets=True))
    assert len(signals.booked) == 2
    assert "2240" in signals.booked[0]
    assert signals.hints == ["företaget har byggnader eller markanläggningar"]
    assert temporary_difference_signals(PLAIN) == ([], [])
