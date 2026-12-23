"""Port of src/lib/transactions/__tests__/category-suggestions.test.ts (30): api.transactions.category_suggestions
(ported early by banking.api.02). Pure; tax's suggestCategory runs as its TS body while it is a stub (the banking
conftest's autouse owner fakes).

Suggestions must carry signal tied to THIS transaction: history is counterparty-keyed with provenance, and when no
source matches, the honest answer is an empty list.

The cases of the f55bc8614 pin whose rule is not ported yet are strict behind_pin on category-suggestions.ts
(banking.delta.17, over bookkeeping's bank-leg.ts, counterparty-templates.ts and skatteverket-payment.ts).
"""

from typing import Any

import pytest
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.port_manifest import behind_pin
from api.transactions.category_suggestions import (
  build_merchant_history,
  get_suggested_categories,
  get_suggested_templates,
  mapping_rule_matches,
  merchant_history_for,
  row_proposal,
)


def behind(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/transactions/category-suggestions.ts", reason)


names_no_one = behind("a bank text that names no one has no history and no rule")
counter_leg = behind("a mapping rule is read by its counter leg")


def tx(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "tx-1",
    "company_id": "company-1",
    "date": "2026-06-01",
    "description": "KORTKÖP POLARN O PYRET",
    "amount": -500,
    "currency": "SEK",
    "merchant_name": "Polarn O. Pyret",
    **overrides,
  }


class TestMerchantHistory:
  ROWS = [
    {"merchant_name": "Polarn O. Pyret", "category": "expense_office"},
    {"merchant_name": "polarn o. pyret", "category": "expense_office"},
    {"merchant_name": "Polarn O. Pyret", "category": "expense_consumables"},
    {"merchant_name": "DNB Bank", "category": "expense_bank_fees"},
    {"merchant_name": None, "category": "expense_other"},
    {"merchant_name": "Ghost AB", "category": None},
  ]

  def test_groups_case_insensitively_by_merchant_and_ignores_null_merchants_categories(self) -> None:
    history = build_merchant_history(self.ROWS)
    assert merchant_history_for(history, "POLARN O. PYRET") == {"expense_office": 2, "expense_consumables": 1}
    assert merchant_history_for(history, "DNB Bank") == {"expense_bank_fees": 1}
    assert merchant_history_for(history, "Unknown Vendor") == {}
    assert merchant_history_for(history, None) == {}

  def test_falls_back_to_the_description_when_merchant_name_is_null_card_purchases(self) -> None:
    history = build_merchant_history(
      [
        {"merchant_name": None, "description": "ANTHROPIC* CLAUDE SUB SAN FRANCISCO", "category": "expense_software"},
        {"merchant_name": None, "description": "ANTHROPIC*CLAUDE SUB +14155551234", "category": "expense_software"},
        {"merchant_name": "Anthropic", "description": "irrelevant when merchant_name set", "category": "expense_software"},
      ]
    )
    assert merchant_history_for(history, None, "ANTHROPIC* CLAUDE SUB LONDON") == {"expense_software": 3}
    assert merchant_history_for(history, "Anthropic") == {"expense_software": 3}

  def test_anchors_on_original_description_so_user_renames_do_not_sever_history(self) -> None:
    history = build_merchant_history(
      [
        {
          "merchant_name": None,
          "description": "Software",
          "original_description": "ANTHROPIC* CLAUDE SUB SAN FRANCISCO",
          "category": "expense_software",
        }
      ]
    )
    assert merchant_history_for(history, None, "ANTHROPIC*CLAUDE SUB +14155551234") == {"expense_software": 1}
    # The renamed title itself is NOT a key when the raw descriptor exists.
    assert merchant_history_for(history, None, "Software") == {}


def rule(**over: Any) -> dict[str, Any]:
  return {
    "id": "rule-1",
    "company_id": "company-1",
    "is_active": True,
    "merchant_pattern": "Myrorna",
    "description_pattern": None,
    "mcc_codes": None,
    "debit_account": "4020",
    "credit_account": "1930",
    "default_private": False,
    "confidence_score": 0.9,
    "priority": 10,
    "source": "user",
    "user_description": None,
    **over,
  }


class TestMappingRulesOnCustomAccounts:
  def test_surfaces_a_rule_booking_on_a_custom_account_instead_of_silently_dropping_it(self) -> None:
    result = get_suggested_categories(tx(merchant_name="Myrorna", description="MYRORNA BUTIK 1"), [rule()], {})
    assert len(result) == 1
    assert {k: result[0][k] for k in ("category", "account", "source", "confidence")} == {  # type: ignore[literal-required]
      "category": "expense_other",
      "account": "4020",
      "source": "mapping_rule",
      "confidence": 0.9,
    }
    assert "konto 4020" in result[0]["match_reason"]

  def test_surfaces_an_unmapped_income_account_with_the_custom_account_diagnostic(self) -> None:
    result = get_suggested_categories(tx(amount=100, merchant_name="Myrorna", description="SWISH MYRORNA"), [rule(debit_account="3020")], {})
    assert len(result) == 1
    assert (result[0]["category"], result[0]["account"], result[0]["source"]) == ("income_other", "3020", "mapping_rule")
    assert "konto 3020" in result[0]["match_reason"]

  def test_accumulates_the_user_description_reason_with_the_custom_account_reason(self) -> None:
    result = get_suggested_categories(
      tx(merchant_name="Myrorna", description="MYRORNA BUTIK 1"), [rule(source="user_description", user_description="Second hand-inköp till butiken")], {}
    )
    assert len(result) == 1
    assert "Matchad på din beskrivning: Second hand-inköp till butiken" in result[0]["match_reason"]
    assert "konto 4020" in result[0]["match_reason"]

  def test_keeps_the_exact_category_for_rules_on_accounts_inside_the_fixed_maps(self) -> None:
    result = get_suggested_categories(
      tx(merchant_name="Anthropic", description="ANTHROPIC* CLAUDE"), [rule(merchant_pattern="Anthropic", debit_account="5420")], {}
    )
    assert len(result) == 1
    assert (result[0]["category"], result[0]["account"], result[0]["source"]) == ("expense_software", "5420", "mapping_rule")
    assert "match_reason" not in result[0]


class TestCounterpartyHistory:
  def test_returns_an_empty_list_not_a_fabricated_spread_when_nothing_matches(self) -> None:
    assert get_suggested_categories(tx(merchant_name="Helt Okänd Motpart", description="XYZ 123"), [], {}) == []

  def test_surfaces_merchant_history_with_provenance_and_occurrence_scaled_confidence(self) -> None:
    result = get_suggested_categories(tx(description="XYZ 123"), [], {"expense_office": 3, "expense_consumables": 1})
    assert len(result) == 2
    assert (result[0]["category"], result[0]["source"], result[0]["confidence"]) == ("expense_office", "history", min(0.85, 0.5 + 3 * 0.06))
    assert "3 gånger tidigare för denna motpart" in result[0]["match_reason"]
    assert result[1]["category"] == "expense_consumables"
    assert "1 gång tidigare" in result[1]["match_reason"]

  def test_caps_history_confidence_at_0_85(self) -> None:
    assert get_suggested_categories(tx(description="XYZ 123"), [], {"expense_office": 50})[0]["confidence"] == 0.85

  def test_filters_history_to_the_transaction_direction(self) -> None:
    assert get_suggested_categories(tx(amount=1000, description="XYZ 123"), [], {"expense_office": 5}) == []


class TestHistoryFollowsTheLearnedCounterpartGuards:
  """crm#1920. A bank's wording for how the money moved, on every such payment whoever was paid: no counterparty, so no
  key to gather tags under."""

  @staticmethod
  def generic(text: str, category: str) -> dict[str, Any]:
    return {"merchant_name": None, "description": text, "original_description": text, "category": category}

  @names_no_one
  def test_gathers_nothing_under_a_bank_text_that_names_no_one(self) -> None:
    history = build_merchant_history(
      [self.generic("INTERNET BET 1", "expense_other"), self.generic("INTERNET BET 1", "expense_other"), self.generic("INSÄTTNING", "income_other")]
    )
    assert history == {}
    assert merchant_history_for(history, None, "INTERNET BET 1") == {}

  @names_no_one
  def test_reads_nothing_for_a_row_whose_text_names_no_one_whatever_the_map_holds(self) -> None:
    # Before the guard both rows keyed on the bank's own words.
    history = {"internet bet 1": {"expense_other": 2}, "internet bet": {"expense_other": 2}}
    assert merchant_history_for(history, None, "INTERNET BET 1") == {}
    assert merchant_history_for(history, "INTERNET BET 4") == {}

  @behind("a tag on a row no live verifikat books is not counted")
  def test_counts_no_tag_on_a_row_no_live_verifikat_books_any_more(self) -> None:
    history = build_merchant_history(
      [
        {"merchant_name": "Zqxw Vrpt", "category": "expense_office", "is_booked": True},
        {"merchant_name": "Zqxw Vrpt", "category": "expense_other", "is_booked": False},
      ]
    )
    assert merchant_history_for(history, "Zqxw Vrpt") == {"expense_office": 1}

  def test_still_gathers_history_when_the_line_names_someone_beside_the_wording(self) -> None:
    history = build_merchant_history([self.generic("INTERNET BET 1 ZQXW FÖRSÄKRING", "expense_other")])
    assert merchant_history_for(history, None, "INTERNET BET 1 ZQXW FÖRSÄKRING") == {"expense_other": 1}

  @behind("a key shorter than two characters has no history")
  def test_gives_a_key_shorter_than_two_characters_no_history(self) -> None:
    history = build_merchant_history([{"merchant_name": "X", "category": "expense_office"}])
    assert merchant_history_for(history, "X") == {}

  @behind("a payment to Skatteverket books on the skattekonto by rule, never by history")
  def test_offers_no_history_for_a_payment_to_skatteverket_the_skattekonto_rule_books_it(self) -> None:
    # The catalog template that books these rows tags them expense_other.
    payment = tx(merchant_name="Skatteverket", description="SKATTEVERKET", amount=-5000)
    result = get_suggested_categories(payment, [], {"expense_other": 5})
    assert not any(s["source"] == "history" for s in result)

  def test_keeps_history_for_money_in_from_skatteverket_which_the_rule_leaves_alone(self) -> None:
    payout = tx(merchant_name="Skatteverket", description="SKATTEVERKET", amount=5000)
    result = get_suggested_categories(payout, [], {"income_other": 2})
    assert [(s["category"], s["source"]) for s in result] == [("income_other", "history")]


TELIA = make_transaction(description="Autogiro Telia 4471028", merchant_name="Telia", amount=-2487.5, mcc_code=None)
BASE_RULE: dict[str, Any] = {
  "id": "r1",
  "user_id": "u1",
  "company_id": "co-1",
  "rule_name": "Telia",
  "rule_type": "description_pattern",
  "priority": 100,
  "mcc_codes": None,
  "merchant_pattern": None,
  "description_pattern": None,
  "amount_min": None,
  "amount_max": None,
  "debit_account": None,
  "credit_account": None,
  "vat_treatment": None,
  "vat_debit_account": None,
  "vat_credit_account": None,
  "risk_level": "LOW",
  "default_private": False,
  "requires_review": False,
  "confidence_score": 0.9,
  "capitalization_threshold": None,
  "capitalized_debit_account": None,
  "source": "user_description",
  "user_description": None,
  "template_id": None,
  "is_active": True,
  "created_at": "",
  "updated_at": "",
}


@pytest.mark.asyncio
class TestRulesThatMatchedVsTemplatesUsedLately:
  async def test_marks_a_rule_that_matched_the_row_as_rule_first_with_the_template_it_names(self) -> None:
    out = await get_suggested_templates(TELIA, "aktiebolag", [{**BASE_RULE, "description_pattern": "telia", "template_id": "telecom_mobile"}])
    assert (out[0]["template_id"], out[0]["source"], out[0]["rule_own"], out[0]["rule_requires_review"]) == ("telecom_mobile", "rule", True, False)

  @behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "mobile telephony books on 6212")
  async def test_finds_the_catalog_template_for_a_rule_that_only_names_an_account(self) -> None:
    out = await get_suggested_templates(TELIA, "aktiebolag", [{**BASE_RULE, "merchant_pattern": "^telia", "debit_account": "6212"}])
    assert out[0]["source"] == "rule"
    assert out[0]["debit_account"] == "6212"

  async def test_offers_a_template_a_rule_points_at_but_did_not_match_as_recent_below_a_keyword_match(self) -> None:
    out = await get_suggested_templates(TELIA, "aktiebolag", [{**BASE_RULE, "description_pattern": "spotify", "template_id": "representation_external"}])
    recent = next(s for s in out if s["template_id"] == "representation_external")
    assert recent["source"] == "recent"
    assert out[-1]["source"] == "recent"
    assert not any(s["source"] == "rule" for s in out)
    # The row never wears it: without a match the chip says Välj kategori.
    chip = row_proposal(out)
    assert chip is None or chip["source"] != "recent"
    assert row_proposal([recent]) is None


def learned_rule(merchant_pattern: str, **over: Any) -> dict[str, Any]:
  return {
    **BASE_RULE,
    "id": "rule-g",
    "user_id": None,
    "rule_name": f"Learned: {merchant_pattern}",
    "rule_type": "merchant_name",
    "priority": 10,
    "merchant_pattern": merchant_pattern,
    "debit_account": "1930",
    "credit_account": "2081",
    "risk_level": "NONE",
    "confidence_score": 0.95,
    "source": "auto",
    **over,
  }


class TestMappingRulesLearnedFromAGenericBankText:
  """crm#1707."""

  @names_no_one
  @pytest.mark.parametrize("text", ["INSÄTTNING", "KORTKÖP", "ÖVERFÖRING", "BG-BETALNING"])
  def test_a_rule_on_a_generic_text_matches_no_row(self, text: str) -> None:
    assert mapping_rule_matches(learned_rule(text), tx(merchant_name=text, description=f"{text} 4455", amount=14000)) is False

  def test_a_rule_on_a_real_merchant_or_a_mixed_text_still_matches(self) -> None:
    assert mapping_rule_matches(learned_rule("Telia"), tx(merchant_name="Telia")) is True
    assert mapping_rule_matches(learned_rule("KORTKÖP ICA MAXI"), tx(merchant_name="KORTKÖP ICA MAXI")) is True
    assert mapping_rule_matches(learned_rule(r"Test \(Pty\) Ltd\."), tx(merchant_name="Test (Pty) Ltd.")) is True

  @names_no_one
  @pytest.mark.asyncio
  async def test_the_generic_rule_is_offered_neither_as_the_row_proposal_nor_as_a_suggested_category(self) -> None:
    deposit = tx(merchant_name="INSÄTTNING", description="STRIPE Shopi", amount=14000)
    generic = learned_rule("INSÄTTNING", template_id="share_capital_deposit")

    templates = await get_suggested_templates(deposit, "aktiebolag", [generic])
    assert not any(s["source"] == "rule" for s in templates)
    chip = row_proposal(templates)
    assert chip is None or chip["template_id"] != "share_capital_deposit"
    assert not any(s["source"] == "mapping_rule" for s in get_suggested_categories(deposit, [generic], {}))


def incoming_rule(**over: Any) -> dict[str, Any]:
  """save_user_mapping_rule stores the booked legs as they were: on money in, the bank is the debit and the account the
  row was booked to is the credit."""
  return learned_rule(**{"merchant_pattern": "Shop payout", "id": "rule-in", "credit_account": "3001", **over})


FORMS = ("aktiebolag", "enskild_firma")


@pytest.mark.asyncio
class TestARuleLearnedOnAnIncomingRowIsReadByItsCounterLeg:
  PAYOUT = tx(merchant_name="Shop payout", description="Shop payout", amount=8180.1)

  @counter_leg
  async def test_proposes_a_template_that_credits_the_rule_account_never_one_that_pays_money_out_of_the_bank(self) -> None:
    out = await get_suggested_templates(self.PAYOUT, "aktiebolag", [incoming_rule()])
    (from_rule,) = [s for s in out if s["source"] == "rule"]
    assert from_rule["credit_account"] == "3001"
    assert from_rule["template_id"] != "financial_loan_repayment"
    assert not any(s["debit_account"] == "2350" for s in out)

  @counter_leg
  async def test_suggests_the_rule_account_as_the_category_account_not_the_bank(self) -> None:
    (suggestion,) = get_suggested_categories(self.PAYOUT, [incoming_rule()], {})
    assert (suggestion["account"], suggestion["source"]) == ("3001", "mapping_rule")

  async def test_a_purchase_rule_on_a_refund_reads_the_purchase_account_never_the_bank(self) -> None:
    refund = tx(merchant_name="Telia", description="Telia", amount=300)
    purchase_rule = incoming_rule(merchant_pattern="Telia", debit_account="6212", credit_account="1930")
    for form in FORMS:
      out = await get_suggested_templates(refund, form, [purchase_rule])
      assert not any(s["source"] == "rule" and (s["debit_account"] == "2350" or s["credit_account"] == "1930") for s in out)
    first = get_suggested_categories(refund, [purchase_rule], {})[0]
    assert (first["account"], first["source"]) == ("6212", "mapping_rule")
    # A row of 0 kr is read the same way.
    assert get_suggested_categories(tx(merchant_name="Telia", amount=0), [purchase_rule], {})[0]["account"] == "6212"

  @counter_leg
  async def test_an_income_rule_on_money_out_reads_the_income_account_never_the_bank(self) -> None:
    back = tx(merchant_name="Shop payout", description="Shop payout", amount=-500)
    for form in FORMS:
      out = await get_suggested_templates(back, form, [incoming_rule()])
      assert not any(s["source"] == "rule" and s["debit_account"] == "1930" for s in out)
    first = get_suggested_categories(back, [incoming_rule()], {})[0]
    assert (first["account"], first["source"]) == ("3001", "mapping_rule")

  @counter_leg
  async def test_a_rule_between_two_own_bank_ledgers_proposes_no_catalog_template_either_way(self) -> None:
    for debit, credit in (("1940", "1930"), ("1930", "1940")):
      transfer = incoming_rule(merchant_pattern="Sparkonto", debit_account=debit, credit_account=credit)
      for amount in (-1000, 1000):
        for form in FORMS:
          out = await get_suggested_templates(tx(merchant_name="Sparkonto", description="Sparkonto", amount=amount), form, [transfer])
          assert not any(s["source"] == "rule" for s in out)

  @behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "mobile telephony books on 6212")
  async def test_an_outgoing_rule_still_reads_its_debit_leg(self) -> None:
    purchase = tx(merchant_name="Telia", description="Telia", amount=-2487.5)
    outgoing = incoming_rule(merchant_pattern="Telia", debit_account="6212", credit_account="1930")
    out = await get_suggested_templates(purchase, "aktiebolag", [outgoing])
    assert next(s for s in out if s["source"] == "rule")["debit_account"] == "6212"
    first = get_suggested_categories(purchase, [outgoing], {})[0]
    assert (first["account"], first["source"]) == ("6212", "mapping_rule")
