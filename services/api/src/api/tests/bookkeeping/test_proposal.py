"""lib/bookkeeping/__tests__/proposal.test.ts: booking proposals from templates and accounts, the categorize body, the
preview input and the why key."""

from typing import Any

import pytest
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.proposal import (
  account_proposal,
  agent_booking_for,
  business_account,
  categorize_body_for,
  category_for_account,
  preview_input_for,
  proposal_from_template,
  proposal_hue,
  why_key_for,
  why_text_sv,
  with_account,
)
from api.bookkeeping.proposal_lines import compute_proposal_lines
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def template(template_id: str) -> Any:
  t = get_template_by_id(template_id)
  assert t is not None
  return t


MOBILE = template("telecom_mobile")
STRIPE = template("payment_fees_eu")


def counterpart(**overrides: Any) -> dict[str, Any]:
  return {
    "template_id": "cp:abc",
    "source": "counterparty",
    "booking": {"kind": "counterparty", "counterparty_template_id": "abc"},
    "name_sv": "Telia",
    "name_en": "Telia",
    "group": "counterparty",
    "debit_account": "6211",
    "credit_account": "1930",
    "confidence": 0.9,
    "description_sv": "",
    "risk_level": "NONE",
    "requires_review": False,
    **overrides,
  }


def test_proposal_from_template_books_a_catalog_template_as_the_template() -> None:
  p = proposal_from_template(MOBILE, "catalog", 0.3)
  assert p["booking"] == {"kind": "template", "template_id": "telecom_mobile", "category": MOBILE["fallback_category"]}
  assert p["name_sv"] == "Mobilabonnemang"
  assert p["debit_account"] == "6211"
  assert p["credit_account"] == "1930"
  assert p["vat_treatment"] == "standard_25"
  assert p["source"] == "catalog"
  assert p["confidence"] == 0.3


def test_account_proposal_puts_the_account_on_the_debit_side_of_an_expense_and_takes_the_category_vat() -> None:
  p = account_proposal(
    {
      "id": "assistant:t1",
      "source": "assistant",
      "account": "6071",
      "label": "Representation",
      "category": "expense_representation",
      "vat_treatment": None,
      "amount": -45,
    }
  )
  assert p["booking"] == {"kind": "account", "account": "6071", "vat_treatment": "reduced_12", "category": "expense_representation"}
  assert p["debit_account"] == "6071"
  assert p["credit_account"] == "1930"


def test_account_proposal_puts_an_income_account_on_the_credit_side() -> None:
  p = account_proposal(
    {
      "id": "account:3001",
      "source": "manual",
      "account": "3001",
      "label": "Försäljning",
      "category": "income_services",
      "vat_treatment": "standard_25",
      "amount": 1000,
    }
  )
  assert business_account(p) == "3001"
  assert p["credit_account"] == "3001"


def test_with_account_turns_any_proposal_into_an_account_booking() -> None:
  p = with_account(proposal_from_template(MOBILE, "rule"), "6230", "standard_25", -100)
  assert p["booking"] == {"kind": "account", "account": "6230", "vat_treatment": "standard_25", "category": MOBILE["fallback_category"]}
  assert p["debit_account"] == "6230"


def test_categorize_body_sends_a_template_by_id() -> None:
  assert categorize_body_for(proposal_from_template(MOBILE, "catalog"), {"dimensions": {"1": "KS01"}}) == {
    "is_business": True,
    "category": MOBILE["fallback_category"],
    "template_id": "telecom_mobile",
    "dimensions": {"1": "KS01"},
  }


def test_categorize_body_sends_a_counterpart_by_its_rule_id_and_nothing_else() -> None:
  assert categorize_body_for(counterpart(), {"vatAmount": 5}) == {"is_business": True, "counterparty_template_id": "abc"}


def test_categorize_body_sends_an_account_with_its_explicit_vat() -> None:
  p = account_proposal(
    {"id": "a", "source": "assistant", "account": "6570", "label": "x", "category": "expense_bank_fees", "vat_treatment": "reverse_charge", "amount": -5}
  )
  assert categorize_body_for(p, {"vatAmount": 1}) == {
    "is_business": True,
    "category": "expense_bank_fees",
    "account_override": "6570",
    "vat_treatment": "reverse_charge",
    "vat_amount": 1,
  }


def test_preview_input_for_a_template_uses_its_entity_resolved_accounts_and_vat() -> None:
  input_ = preview_input_for(proposal_from_template(STRIPE, "catalog"), {"amount": -100, "amountSek": -100, "entityType": "aktiebolag"})
  assert input_["templateDebitAccount"] == "6570"
  assert input_["templateCreditAccount"] == "1930"
  assert input_["templateVatTreatment"] == "reverse_charge"
  assert "6570" in [line["account"] for line in compute_proposal_lines(input_)]


def test_preview_input_for_an_account_booking_takes_the_category_path_with_the_explicit_vat() -> None:
  p = account_proposal(
    {"id": "a", "source": "assistant", "account": "6071", "label": "x", "category": "expense_representation", "vat_treatment": "reduced_12", "amount": -45}
  )
  input_ = preview_input_for(p, {"amount": -45, "amountSek": -45})
  assert input_["category"] == "expense_representation"
  assert input_["accountOverride"] == "6071"
  assert input_["vatTreatment"] == "reduced_12"
  accounts = [line["account"] for line in compute_proposal_lines(input_)]
  assert "6071" in accounts
  assert "2641" in accounts


def test_preview_input_for_a_counterpart_pattern_uses_its_own_lines() -> None:
  p = counterpart(line_pattern=[{"account": "6211", "type": "business", "share": 1}])
  input_ = preview_input_for(p, {"amount": -100, "amountSek": -100})
  assert input_["linePattern"] == p["line_pattern"]
  assert input_["templateDebitAccount"] == "6211"


def test_why_key_names_the_evidence_per_source() -> None:
  assert why_key_for({"source": "rule"}) == {"key": "rec_why_rule"}
  assert why_key_for({"source": "counterparty", "seen_count": 4}) == {"key": "rec_why_counterparty", "values": {"count": 4}}
  assert why_key_for({"source": "assistant", "has_underlag": True}) == {"key": "rec_why_assistant_doc"}
  assert why_key_for({"source": "manual"}) == {"key": "rec_why_manual"}


# Not in the TS suite: the rest of proposal.ts (hue, Swedish why, agent booking, category for an account).


def test_proposal_hue_reads_the_template_group_or_the_business_account_class() -> None:
  assert proposal_hue(proposal_from_template(MOBILE, "catalog")) == "blue"
  assert proposal_hue(counterpart()) == "rose"


def test_why_text_sv_counts_gang_and_ganger() -> None:
  assert why_text_sv({"source": "counterparty"}) == "Bokförd så 1 gång tidigare"
  assert why_text_sv({"source": "counterparty", "seen_count": 3}) == "Bokförd så 3 gånger tidigare"
  assert why_text_sv({"source": "assistant"}) == "Assistentens läsning av raden"
  assert why_text_sv({"source": "manual"}) == "Vald av användaren"


def test_agent_booking_for_each_kind() -> None:
  assert agent_booking_for(proposal_from_template(MOBILE, "catalog")) == {
    "category": MOBILE["fallback_category"],
    "account_override": "6211",
    "vat_treatment": "standard_25",
  }
  two = [{"account": "6211", "type": "business"}, {"account": "6212", "type": "business"}]
  assert agent_booking_for(counterpart(line_pattern=two)) is None
  assert agent_booking_for(counterpart(vat_treatment="standard_25")) == {
    "category": category_for_account("6211"),
    "account_override": "6211",
    "vat_treatment": "standard_25",
  }


def test_category_for_account_prefers_the_named_category_then_the_mapping() -> None:
  assert category_for_account("6211", None, "expense_telecom") == "expense_telecom"
  assert category_for_account("5420") == "expense_software"
  assert category_for_account("3999") == "income_other"
  assert category_for_account("9999") == "expense_other"
