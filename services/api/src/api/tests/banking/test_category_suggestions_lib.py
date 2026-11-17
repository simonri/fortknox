"""Port of src/lib/transactions/__tests__/category-suggestions.test.ts (14): api.transactions.category_suggestions
(ported early by banking.api.02). Pure; tax's suggestCategory runs as its TS body while it is a stub (the banking
conftest's autouse owner fakes).

Suggestions must carry signal tied to THIS transaction: history is counterparty-keyed with provenance, and when no
source matches, the honest answer is an empty list.
"""

from typing import Any

import pytest
from api.tests.fixtures.accounted_rows import make_transaction
from api.transactions.category_suggestions import (
  build_merchant_history,
  get_suggested_categories,
  get_suggested_templates,
  merchant_history_for,
  row_proposal,
)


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
    result = get_suggested_categories(tx(merchant_name="Anthropic", description="ANTHROPIC* CLAUDE"), [rule(merchant_pattern="Anthropic", debit_account="5420")], {})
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

  async def test_finds_the_catalog_template_for_a_rule_that_only_names_an_account(self) -> None:
    out = await get_suggested_templates(TELIA, "aktiebolag", [{**BASE_RULE, "merchant_pattern": "^telia", "debit_account": "6211"}])
    assert out[0]["source"] == "rule"
    assert out[0]["debit_account"] == "6211"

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
