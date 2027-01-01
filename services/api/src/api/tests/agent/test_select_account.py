"""Port of src/lib/agent/categorize/__tests__/select-account.test.ts; the prompts and a grid of answers are compared with
Accounted's own in tests/parity/agent/test_parity_agent_api04.py."""

from dataclasses import dataclass, field
from typing import Any

import pytest
from api.agent.categorize import select_account as selector
from api.agent.categorize.select_account import AccountSelection, select_account
from api.ai.types import AiUsage, GenerateStructuredRequest, GenerateStructuredResult
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.category_mapping import get_default_account_for_category, get_default_vat_treatment_for_category

pytestmark = pytest.mark.asyncio

CAND: dict[str, Any] = {
  "account": "5410",
  "label": "Förbrukningsinventarier",
  "vatTreatment": "standard_25",
  "source": "counterparty_template",
  "confidence": 0.9,
}
MEAL_ABROAD = {"merchant_name": None, "description": "BUN MEE SAN FRANCISCO", "amount": -473.63, "currency": "SEK"}


def pick(choice: str, *, confidence: str = "high", moms: str | None = None) -> dict[str, Any]:
  return {"reasoning": "resonemang", "choice": choice, "confidence": confidence, **({"moms": moms} if moms else {})}


@dataclass
class Model:
  """Answers its picks in turn, the last one repeating."""

  picks: list[dict[str, Any]] = field(default_factory=lambda: [pick("cand:0")])
  asked: list[GenerateStructuredRequest] = field(default_factory=list)

  async def generate_structured(self, request: GenerateStructuredRequest) -> GenerateStructuredResult:
    answer = self.picks[min(len(self.asked), len(self.picks) - 1)]
    self.asked.append(request)
    return GenerateStructuredResult(value=answer, model="qwen3.8", usage=AiUsage())

  async def select(self, *picks: dict[str, Any], **over: Any) -> AccountSelection:
    self.asked = []
    if picks:
      self.picks = list(picks)
    given: dict[str, Any] = {
      "company_id": None,
      "transaction": {"merchant_name": "Biltema", "description": "Kortköp Biltema", "amount": -499, "currency": "SEK"},
      "underlag": None,
      "candidates": [CAND],
      "entity_type": "aktiebolag",
      "vat_registered": True,
      "samples": 1,
    }
    return await select_account(**{**given, **over})

  @property
  def request(self) -> GenerateStructuredRequest:
    return self.asked[0]

  def enum(self, name: str) -> list[str]:
    return self.request.schema.json_schema["properties"][name]["enum"]


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Model:
  model = Model()
  monkeypatch.setattr(selector, "get_ai_service", lambda: model)
  return model


class TestSelectAccount:
  async def test_resolves_a_chosen_candidate_to_its_account_and_vat(self, model: Model) -> None:
    res = await model.select()
    assert (res.account, res.from_candidate, res.vat_treatment, res.model) == ("5410", True, "standard_25", "qwen3.8")
    assert res.choice == {"kind": "candidate", "account": "5410"}
    assert res.confidence > 0

  async def test_resolves_a_chosen_category_to_its_default_account_and_vat(self, model: Model) -> None:
    res = await model.select(pick("cat:expense_software"), candidates=[])
    assert res.category == "expense_software"
    assert res.account == get_default_account_for_category("expense_software", "aktiebolag")
    assert res.vat_treatment == get_default_vat_treatment_for_category("expense_software")
    assert not res.from_candidate

  async def test_needs_review_yields_no_account_and_zero_confidence(self, model: Model) -> None:
    res = await model.select(pick("needs_review"))
    assert (res.account, res.category, res.confidence) == (None, None, 0)
    assert res.choice == {"kind": "needs_review"}

  async def test_an_unknown_choice_is_needs_review(self, model: Model) -> None:
    res = await model.select(pick("cand:99"))
    assert res.choice == {"kind": "needs_review"}
    assert res.account is None

  async def test_applies_reverse_charge_only_for_a_vat_registered_company(self, model: Model) -> None:
    chosen = pick("cat:expense_professional_services", moms="omvand_eu")
    yes = await model.select(chosen, candidates=[])
    assert (yes.vat_case, yes.reverse_charge, yes.vat_treatment, yes.reverse_charge_kind) == ("reverse_charge_eu", True, "reverse_charge", "eu_services")
    no = await model.select(chosen, candidates=[], vat_registered=False)
    assert no.vat_treatment != "reverse_charge"
    assert no.reverse_charge_kind is None

  async def test_tells_a_service_from_outside_the_eu_from_one_inside_it(self, model: Model) -> None:
    chosen = pick("cat:expense_software", moms="omvand_utanfor_eu")
    res = await model.select(chosen, candidates=[])
    assert (res.vat_case, res.reverse_charge, res.vat_treatment) == ("reverse_charge_non_eu", True, "reverse_charge")
    assert res.reverse_charge_kind == "non_eu_services"
    unregistered = await model.select(chosen, candidates=[], vat_registered=False)
    assert unregistered.vat_treatment != "reverse_charge"
    assert unregistered.reverse_charge_kind is None

  async def test_names_no_box_for_a_reverse_charge_it_only_took_over_from_a_candidate(self, model: Model) -> None:
    res = await model.select(pick("cand:0", moms="sverige"), candidates=[{**CAND, "vatTreatment": "reverse_charge"}])
    assert (res.vat_treatment, res.reverse_charge_kind) == ("reverse_charge", None)

  async def test_books_swedish_moms_when_the_underlag_shows_it_over_a_candidates_reverse_charge(self, model: Model) -> None:
    res = await model.select(
      pick("cand:0", moms="sverige"),
      candidates=[{**CAND, "account": "5420", "vatTreatment": "reverse_charge"}],
      underlag="Leverantör: Microsoft\nMoms 25 %: 107,09 kr\nSumma: 535,45 kr",
    )
    assert (res.vat_treatment, res.reverse_charge_kind) == ("standard_25", None)

  async def test_keeps_the_candidates_reverse_charge_when_the_model_left_moms_unsaid(self, model: Model) -> None:
    res = await model.select(pick("cand:0"), candidates=[{**CAND, "vatTreatment": "reverse_charge"}], underlag="Leverantör: Adobe\nSumma: 300 kr")
    assert res.vat_treatment == "reverse_charge"

  async def test_never_applies_reverse_charge_to_needs_review(self, model: Model) -> None:
    res = await model.select(pick("needs_review", moms="omvand_eu"))
    assert (res.reverse_charge, res.vat_case) == (False, "domestic")


class TestWhereThePurchaseIsTaxed:
  async def test_books_a_purchase_used_on_the_spot_abroad_without_swedish_moms(self, model: Model) -> None:
    assert get_default_vat_treatment_for_category("expense_travel") == "standard_25"
    res = await model.select(pick("cat:expense_travel", moms="utomlands"), candidates=[], transaction=MEAL_ABROAD)
    assert res.account == get_default_account_for_category("expense_travel", "aktiebolag")
    assert (res.vat_case, res.vat_treatment, res.reverse_charge, res.reverse_charge_kind) == ("abroad", "exempt", False, None)

  async def test_overrides_a_candidate_learned_with_swedish_moms_too(self, model: Model) -> None:
    res = await model.select(pick("cand:0", moms="utomlands"), transaction=MEAL_ABROAD)
    assert (res.account, res.vat_treatment) == ("5410", "exempt")

  async def test_keeps_the_default_for_a_purchase_in_sweden_said_or_unsaid(self, model: Model) -> None:
    assert (await model.select(pick("cat:expense_travel", moms="sverige"), candidates=[])).vat_treatment == "standard_25"
    unsaid = await model.select(pick("cat:expense_travel"), candidates=[])
    assert (unsaid.vat_case, unsaid.vat_treatment) == ("domestic", "standard_25")

  @pytest.mark.parametrize("moms", ["usa", "constructor", "reverse_charge_non_eu", "omvand_eu_vara"])
  async def test_reads_an_answer_outside_the_closed_set_as_the_default(self, model: Model, moms: str) -> None:
    res = await model.select(pick("cat:expense_travel", moms=moms), candidates=[])
    assert (res.vat_case, res.vat_treatment) == ("domestic", "standard_25")

  async def test_never_touches_money_coming_in(self, model: Model) -> None:
    incoming = {"description": "Inbetalning", "amount": 1000, "currency": "SEK"}
    res = await model.select(pick("cat:income_services", moms="utomlands"), candidates=[], transaction=incoming)
    assert res.vat_treatment == get_default_vat_treatment_for_category("income_services")

  async def test_books_a_journey_to_or_from_another_country_without_swedish_moms(self, model: Model) -> None:
    flight = {"description": "RYANAIR", "amount": -1290, "currency": "SEK"}
    res = await model.select(pick("cat:expense_travel:persontransport", moms="utomlands"), candidates=[], transaction=flight)
    assert (res.account, res.vat_treatment) == ("5810", "exempt")
    assert "resa mellan Sverige och ett annat land" in (model.request.system or "")

  async def test_offers_the_model_exactly_the_four_answers_the_booking_can_carry(self, model: Model) -> None:
    await model.select()
    assert model.enum("moms") == ["sverige", "utomlands", "omvand_eu", "omvand_utanfor_eu"]
    assert "reverse_charge" not in model.request.schema.json_schema["properties"]
    for answer in model.enum("moms"):
      assert f'"{answer}"' in (model.request.system or "")


class TestTravelPricedByTheCatalog:
  async def test_books_a_ticket_in_sweden_at_6_percent(self, model: Model) -> None:
    train = {"description": "ARLANDA EXPRESS", "amount": -320, "currency": "SEK"}
    res = await model.select(pick("cat:expense_travel:persontransport", moms="sverige"), candidates=[], transaction=train)
    template = get_template_by_id("travel_transport")
    assert template is not None
    assert (res.category, res.account, res.vat_treatment) == ("expense_travel", template["debit_account"], "reduced_6")
    assert res.choice == {"kind": "category", "category": "expense_travel", "template": "travel_transport"}

  async def test_books_a_hotel_night_in_sweden_at_12_percent_on_the_hotel_account(self, model: Model) -> None:
    res = await model.select(pick("cat:expense_travel:logi"), candidates=[])
    template = get_template_by_id("travel_hotel")
    assert template is not None
    assert (res.account, res.vat_treatment) == (template["debit_account"], "reduced_12")

  async def test_keeps_the_plain_travel_option_at_the_category_default(self, model: Model) -> None:
    res = await model.select(pick("cat:expense_travel"), candidates=[])
    assert (res.account, res.vat_treatment) == (get_default_account_for_category("expense_travel", "aktiebolag"), "standard_25")

  async def test_books_no_moms_line_for_a_company_that_is_not_vat_registered(self, model: Model) -> None:
    assert (await model.select(pick("cat:expense_travel:persontransport"), candidates=[], vat_registered=False)).vat_treatment == "exempt"

  async def test_lists_both_travel_options_right_after_the_plain_one(self, model: Model) -> None:
    await model.select()
    ids = model.enum("choice")
    at = ids.index("cat:expense_travel")
    assert ids[at : at + 3] == ["cat:expense_travel", "cat:expense_travel:persontransport", "cat:expense_travel:logi"]
    assert "cat:expense_travel:persontransport → Resor: biljett för persontransport" in model.request.prompt


class TestSelfConsistency:
  async def test_defaults_to_three_samples_and_the_majority_wins(self, model: Model) -> None:
    res = await model.select(pick("cand:0"), pick("cand:0"), pick("cat:expense_other"), samples=None)
    assert len(model.asked) == 3
    assert res.choice == {"kind": "candidate", "account": "5410"}
    assert res.agreement == 0.67

  async def test_a_single_sample_has_full_agreement(self, model: Model) -> None:
    assert (await model.select(samples=1)).agreement == 1
    assert len(model.asked) == 1

  async def test_lower_agreement_lowers_an_unbacked_confidence(self, model: Model) -> None:
    split = await model.select(pick("cat:expense_office"), pick("cat:expense_office"), pick("cat:expense_travel"), candidates=[], samples=3)
    assert (split.confidence, split.agreement) == (0.47, 0.67)

  async def test_an_unbacked_guess_never_reaches_the_saker_band(self, model: Model) -> None:
    assert (await model.select(pick("cat:expense_software"), candidates=[])).confidence == 0.7

  async def test_a_backed_pick_takes_the_candidates_confidence_reduced_when_the_model_is_unsure(self, model: Model) -> None:
    assert (await model.select(pick("cand:0", confidence="low"))).confidence == 0.68

  async def test_a_backed_pick_the_model_is_sure_about_keeps_it_all(self, model: Model) -> None:
    assert (await model.select(pick("cand:0", confidence="high"))).confidence == 0.9


class TestPromptAndSchema:
  async def test_builds_a_closed_enum_with_the_reasoning_first(self, model: Model) -> None:
    await model.select()
    assert next(iter(model.request.schema.json_schema["properties"])) == "reasoning"
    assert {"cand:0", "cat:expense_software", "needs_review"} <= set(model.enum("choice"))
    assert "BAS" in (model.request.system or "")

  async def test_puts_the_candidate_and_the_underlag_into_the_prompt(self, model: Model) -> None:
    await model.select(underlag="Leverantör: Biltema AB\nSumma: 499 kr")
    for part in ("KANDIDATKONTON", "konto 5410", "Biltema", "Underlag", "Summa: 499 kr"):
      assert part in model.request.prompt

  async def test_omits_the_candidate_block_when_there_are_none(self, model: Model) -> None:
    await model.select(pick("cat:expense_other"), candidates=[])
    assert "KANDIDATKONTON" not in model.request.prompt
    assert "KATEGORIER" in model.request.prompt


class TestVatRegistration:
  async def test_resolves_the_category_default_to_exempt_for_a_non_registered_company(self, model: Model) -> None:
    chosen = pick("cat:expense_software")
    assert (await model.select(chosen, candidates=[])).vat_treatment == "standard_25"
    no = await model.select(chosen, candidates=[], vat_registered=False)
    assert (no.account, no.vat_treatment) == (get_default_account_for_category("expense_software", "aktiebolag"), "exempt")

  async def test_resolves_a_candidate_learned_with_25_percent_to_exempt_too(self, model: Model) -> None:
    res = await model.select(pick("cand:0"), vat_registered=False)
    assert (res.account, res.from_candidate, res.vat_treatment) == ("5410", True, "exempt")

  async def test_leaves_an_unknown_registration_untouched(self, model: Model) -> None:
    assert (await model.select(pick("cat:expense_software"), candidates=[], vat_registered=None)).vat_treatment == "standard_25"
