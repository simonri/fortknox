"""lib/bookkeeping/__tests__/proposal.test.ts: booking proposals from templates and accounts, the person's own pick over
the assistant's, the basis box of a reverse charge, the categorize body and an agent's arguments, the why key and text.

The cases on head-only names (carriedCategory, categorizeArgsFor, slateAccount, reverseChargeKindOf,
withReverseChargeKind, PROPOSAL_REVERSE_CHARGE_KINDS) reach them through the module, so the file collects while
proposal.ts is behind the pin."""

from typing import Any, cast

import pytest
from api.bookkeeping import proposal as proposal_module
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.proposal import (
  account_proposal,
  agent_booking_for,
  business_account,
  categorize_body_for,
  category_for_account,
  proposal_from_template,
  proposal_hue,
  why_key_for,
  why_text_sv,
)
from api.bookkeeping.proposal_preview import to_proposal_lines
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.port_manifest import behind_pin

PROPOSAL_HEAD = behind_pin("files", "src/lib/bookkeeping/proposal.ts", "the person's pick, the basis box, proposal_id and categorizeArgsFor")
TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "telecom_mobile on 6212, it_saas_non_eu in the catalog")
TO_PROPOSAL_LINES = "api.bookkeeping.proposal_preview.to_proposal_lines"

with_account = cast(Any, proposal_module.with_account)
mapping_from_category = cast(Any, build_mapping_result_from_category)


def head(name: str) -> Any:
  return getattr(proposal_module, name)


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


def assistant(**overrides: Any) -> dict[str, Any]:
  return account_proposal({"id": "assistant:t1", "source": "assistant", **overrides})


def transaction(amount_sek: Any = -1000, exchange_rate: Any = 1) -> dict[str, Any]:
  return {"id": "t1", "amount": -1000, "currency": "SEK", "amount_sek": amount_sek, "exchange_rate": exchange_rate}


def contains(actual: dict[str, Any], **expected: Any) -> bool:
  """expect.objectContaining."""
  return all(actual.get(k) == v for k, v in expected.items())


# ── proposalFromTemplate ─────────────────────────────────────────────────────────────────────────────────────────


@TEMPLATES_HEAD
def test_proposal_from_template_books_a_catalog_template_as_the_template() -> None:
  p = proposal_from_template(MOBILE, "catalog", 0.3)
  assert p["booking"] == {"kind": "template", "template_id": "telecom_mobile", "category": MOBILE["fallback_category"]}
  assert p["name_sv"] == "Mobilabonnemang"
  assert p["debit_account"] == "6212"
  assert p["credit_account"] == "1930"
  assert p["vat_treatment"] == "standard_25"
  assert p["source"] == "catalog"
  assert p["confidence"] == 0.3


# ── accountProposal ──────────────────────────────────────────────────────────────────────────────────────────────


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


# ── withAccount ──────────────────────────────────────────────────────────────────────────────────────────────────


def test_with_account_turns_any_proposal_into_an_account_booking() -> None:
  p = with_account(proposal_from_template(MOBILE, "rule"), "6230", "standard_25", -100)
  assert p["booking"] == {"kind": "account", "account": "6230", "vat_treatment": "standard_25", "category": MOBILE["fallback_category"]}
  assert p["debit_account"] == "6230"


@PROPOSAL_HEAD
def test_with_account_makes_the_booking_the_persons_own_named_by_the_account_they_picked() -> None:
  # PostHog 170: the review kept naming the machine's pick over an account the person had changed.
  picked = assistant(
    account="6991",
    label="Övriga kostnader",
    category="expense_other",
    vat_treatment="standard_25",
    amount=-100,
    confidence=0.5,
    description="Ser ut som en övrig kostnad.",
    has_underlag=True,
  )
  p = with_account({**picked, "default_dimensions": {"1": "KS01"}}, "7699", "standard_25", -100, "Övriga personalkostnader")
  assert p == {
    "template_id": "account:7699",
    "source": "manual",
    "booking": {"kind": "account", "account": "7699", "vat_treatment": "standard_25", "category": "expense_other"},
    "name_sv": "Övriga personalkostnader",
    "name_en": "Övriga personalkostnader",
    "group": "account",
    "debit_account": "7699",
    "credit_account": "1930",
    "confidence": 1,
    "description_sv": "",
    "risk_level": "LOW",
    "requires_review": False,
    "vat_treatment": "standard_25",
    "default_dimensions": {"1": "KS01"},
  }
  assert why_key_for(p) == {"key": "rec_why_manual"}


@PROPOSAL_HEAD
def test_with_account_keeps_the_name_when_only_the_vat_changes() -> None:
  picked = assistant(account="5410", label="Förbrukningsinventarier", category="expense_equipment", vat_treatment="standard_25", amount=-100)
  p = with_account(picked, "5410", "reduced_12", -100)
  assert (p["source"], p["name_sv"], p["vat_treatment"]) == ("manual", "Förbrukningsinventarier", "reduced_12")
  assert p["booking"] == {"kind": "account", "account": "5410", "vat_treatment": "reduced_12", "category": "expense_equipment"}


@PROPOSAL_HEAD
def test_with_account_leaves_a_counterpart_rules_lines_and_evidence_behind() -> None:
  cp = counterpart(seen_count=4, rule_mode="auto", line_pattern=[{"account": "6211", "type": "business", "share": 1}])
  p = with_account(cp, "6230", "standard_25", -100, "Datakommunikation")
  assert p["booking"] == {"kind": "account", "account": "6230", "vat_treatment": "standard_25", "category": "expense_other"}
  assert "line_pattern" not in p
  assert "seen_count" not in p
  assert "rule_mode" not in p


# PostHog 170: the assistant read an invoice with 25 % moms as a private cost (2893 in an aktiebolag, category
# 'private'). The person set a cost account instead and the review said 25 %, but the category stayed 'private', which
# books no moms line on any account.


def private_pick() -> dict[str, Any]:
  return assistant(account="2893", label="Skuld till ägare", category="private", vat_treatment="exempt", amount=-1000)


@PROPOSAL_HEAD
def test_over_the_private_pick_books_a_cost_account_set_by_hand_as_a_cost_with_the_moms_the_review_shows() -> None:
  p = with_account(private_pick(), "7699", "standard_25", -1000)
  assert p["booking"] == {"kind": "account", "account": "7699", "vat_treatment": "standard_25", "category": "expense_other"}
  assert contains(categorize_body_for(p), category="expense_other", account_override="7699", vat_treatment="standard_25")


@pytest.mark.needs_stub(TO_PROPOSAL_LINES)
@PROPOSAL_HEAD
def test_over_the_private_pick_the_preview_books_the_body_the_override_on_the_business_side() -> None:
  body = categorize_body_for(with_account(private_pick(), "7699", "standard_25", -1000))
  tx = transaction()
  mapping = dict(build_mapping_result_from_category(body["category"], tx, True, "aktiebolag", body["vat_treatment"]))
  mapping["debit_account"] = body["account_override"]
  lines = to_proposal_lines(tx, build_transaction_entry_lines(tx, mapping))
  for expected in (
    {"side": "debet", "account": "7699", "amount": 800},
    {"side": "debet", "account": "2641", "amount": 200},
    {"side": "kredit", "account": "1930", "amount": 1000, "settlement": True},
  ):
    assert expected in lines


@PROPOSAL_HEAD
def test_over_the_private_pick_sends_a_category_the_server_books_moms_for() -> None:
  tx = transaction(amount_sek=None, exchange_rate=None)
  carried = mapping_from_category("private", tx, True, "aktiebolag", "standard_25", None, True)
  assert carried["vat_lines"] == []
  body = categorize_body_for(with_account(private_pick(), "7699", "standard_25", -1000))
  booked = mapping_from_category(body["category"], tx, True, "aktiebolag", body["vat_treatment"], None, True)
  assert len(booked["vat_lines"]) == 1
  assert contains(booked["vat_lines"][0], account_number="2641", debit_amount=200, credit_amount=0)


def test_over_the_private_pick_stays_private_while_the_person_keeps_it_on_a_balance_sheet_account() -> None:
  p = with_account(private_pick(), "2898", "exempt", -1000)
  assert p["booking"] == {"kind": "account", "account": "2898", "vat_treatment": "exempt", "category": "private"}


# ── carriedCategory ──────────────────────────────────────────────────────────────────────────────────────────────


@PROPOSAL_HEAD
def test_carried_category_carries_an_expense_or_income_category_over_to_the_new_account() -> None:
  carried_category = head("carried_category")
  assert carried_category("expense_representation", "6072", -100) == "expense_representation"
  assert carried_category("income_services", "3002", 100) == "income_services"


@PROPOSAL_HEAD
def test_carried_category_does_not_carry_a_category_that_books_no_moms_onto_a_cost_or_revenue_account() -> None:
  carried_category = head("carried_category")
  assert carried_category("private", "7699", -100) == "expense_other"
  assert carried_category("private", "3001", 100) == "income_other"
  assert carried_category("uncategorized", "5410", -100) == "expense_other"


@PROPOSAL_HEAD
def test_carried_category_keeps_it_on_a_balance_sheet_account() -> None:
  carried_category = head("carried_category")
  assert carried_category("private", "2893", -100) == "private"
  assert carried_category("private", "2018", 100) == "private"


@PROPOSAL_HEAD
def test_carried_category_keeps_the_basis_box_of_a_reverse_charge_across_an_account_change_and_off_another_treatment() -> None:
  non_eu = account_proposal(
    {
      "id": "a",
      "source": "assistant",
      "account": "5420",
      "label": "x",
      "category": "expense_software",
      "vat_treatment": "reverse_charge",
      "reverse_charge_kind": "non_eu_services",
      "amount": -200,
    }
  )
  moved = with_account(non_eu, "6540", "reverse_charge", -200)
  assert moved["booking"] == {
    "kind": "account",
    "account": "6540",
    "vat_treatment": "reverse_charge",
    "category": "expense_software",
    "reverse_charge_kind": "non_eu_services",
  }
  swedish = with_account(moved, "6540", "standard_25", -200)
  assert "reverse_charge_kind" not in swedish["booking"]
  assert "reverse_charge_kind" not in categorize_body_for(swedish)


# ── the basis box of a reverse charge in the review (accounted#35) ───────────────────────────────────────────────
# Picking the VAT treatment again gave plain reverse charge, which books an EU service (ruta 21), and nothing in the
# review could name another box.


def non_eu() -> dict[str, Any]:
  return assistant(
    account="5420", label="Programvaror", category="expense_software", vat_treatment="reverse_charge", reverse_charge_kind="non_eu_services", amount=-200
  )


@PROPOSAL_HEAD
def test_basis_box_comes_back_with_the_box_the_review_last_held_when_reverse_charge_is_picked_again() -> None:
  swedish = with_account(non_eu(), "5420", "standard_25", -200, None, head("reverse_charge_kind_of")(non_eu()))
  again = with_account(swedish, "5420", "reverse_charge", -200, None, "non_eu_services")
  assert again["booking"] == {
    "kind": "account",
    "account": "5420",
    "vat_treatment": "reverse_charge",
    "category": "expense_software",
    "reverse_charge_kind": "non_eu_services",
  }


@PROPOSAL_HEAD
def test_basis_box_prefers_the_box_the_booking_has_over_the_one_remembered() -> None:
  p = with_account(non_eu(), "6540", "reverse_charge", -200, None, "eu_goods")
  assert head("reverse_charge_kind_of")(p) == "non_eu_services"


@PROPOSAL_HEAD
def test_basis_box_names_no_box_when_none_was_ever_said() -> None:
  swedish = account_proposal(
    {"id": "a", "source": "assistant", "account": "6540", "label": "x", "category": "expense_software", "vat_treatment": "standard_25", "amount": -200}
  )
  rc = with_account(swedish, "6540", "reverse_charge", -200)
  assert "reverse_charge_kind" not in rc["booking"]
  assert head("reverse_charge_kind_of")(rc) is None


@PROPOSAL_HEAD
def test_basis_box_lets_the_person_pick_each_box_on_the_account_the_booking_has_as_their_own_booking() -> None:
  for kind in head("PROPOSAL_REVERSE_CHARGE_KINDS"):
    p = head("with_reverse_charge_kind")(non_eu(), kind, -200)
    assert p["booking"] == {
      "kind": "account",
      "account": "5420",
      "vat_treatment": "reverse_charge",
      "category": "expense_software",
      "reverse_charge_kind": kind,
    }
    assert (p["source"], p["name_sv"]) == ("manual", "Programvaror")
    assert categorize_body_for(p) == {
      "is_business": True,
      "category": "expense_software",
      "account_override": "5420",
      "vat_treatment": "reverse_charge",
      "reverse_charge_kind": kind,
    }


@TEMPLATES_HEAD
@PROPOSAL_HEAD
def test_basis_box_turns_a_catalog_template_into_a_reverse_charge_on_its_business_account() -> None:
  p = head("with_reverse_charge_kind")(proposal_from_template(MOBILE, "catalog"), "eu_services", -100)
  assert p["booking"] == {
    "kind": "account",
    "account": "6212",
    "vat_treatment": "reverse_charge",
    "category": MOBILE["fallback_category"],
    "reverse_charge_kind": "eu_services",
  }


@TEMPLATES_HEAD
@PROPOSAL_HEAD
def test_basis_box_carries_the_box_a_catalog_template_books_when_another_account_is_set_on_it() -> None:
  reverse_charge_kind_of = head("reverse_charge_kind_of")
  saas_non_eu = proposal_from_template(template("it_saas_non_eu"), "catalog")
  assert reverse_charge_kind_of(saas_non_eu) == "non_eu_services"
  moved = with_account(saas_non_eu, "6540", "reverse_charge", -200)
  assert contains(moved["booking"], account="6540", vat_treatment="reverse_charge", reverse_charge_kind="non_eu_services")
  assert reverse_charge_kind_of(proposal_from_template(MOBILE, "catalog")) is None


@PROPOSAL_HEAD
def test_basis_box_offers_the_three_boxes_the_categorize_body_takes_in_momsdeklaration_order() -> None:
  assert list(head("PROPOSAL_REVERSE_CHARGE_KINDS")) == ["eu_goods", "eu_services", "non_eu_services"]


@PROPOSAL_HEAD
@pytest.mark.parametrize(("kind", "basis"), [("eu_goods", "4515"), ("eu_services", "4535"), ("non_eu_services", "4531")])
def test_basis_box_books_its_basis_against_4598_fiktiv_moms_2645_2614(kind: str, basis: str) -> None:
  body = categorize_body_for(head("with_reverse_charge_kind")(non_eu(), kind, -1000))
  tx = transaction()
  mapping = mapping_from_category(body["category"], tx, True, "aktiebolag", body["vat_treatment"], None, True, body.get("reverse_charge_kind"))
  vat_lines = mapping["vat_lines"]
  assert len(vat_lines) == 4
  assert contains(vat_lines[0], account_number="2645", debit_amount=250, credit_amount=0)
  assert contains(vat_lines[1], account_number="2614", debit_amount=0, credit_amount=250)
  assert contains(vat_lines[2], account_number=basis, debit_amount=1000, credit_amount=0)
  assert contains(vat_lines[3], account_number="4598", debit_amount=0, credit_amount=1000)


# ── categorizeBodyFor ────────────────────────────────────────────────────────────────────────────────────────────


@PROPOSAL_HEAD
def test_categorize_body_sends_a_template_by_id() -> None:
  assert categorize_body_for(proposal_from_template(MOBILE, "catalog"), {"dimensions": {"1": "KS01"}}) == {
    "is_business": True,
    "category": MOBILE["fallback_category"],
    "template_id": "telecom_mobile",
    "dimensions": {"1": "KS01"},
    "proposal_id": "telecom_mobile",
  }


@PROPOSAL_HEAD
def test_categorize_body_sends_a_counterpart_by_its_rule_id_and_nothing_else() -> None:
  assert categorize_body_for(counterpart(), {"vatAmount": 5}) == {"is_business": True, "counterparty_template_id": "abc", "proposal_id": "cp:abc"}


@PROPOSAL_HEAD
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
    "proposal_id": "a",
  }


@PROPOSAL_HEAD
def test_categorize_body_sends_the_basis_box_of_a_reverse_charge_that_names_one() -> None:
  p = account_proposal(
    {
      "id": "a",
      "source": "assistant",
      "account": "5420",
      "label": "x",
      "category": "expense_software",
      "vat_treatment": "reverse_charge",
      "reverse_charge_kind": "non_eu_services",
      "amount": -200,
    }
  )
  assert categorize_body_for(p) == {
    "is_business": True,
    "category": "expense_software",
    "account_override": "5420",
    "vat_treatment": "reverse_charge",
    "reverse_charge_kind": "non_eu_services",
    "proposal_id": "a",
  }


def test_categorize_body_names_no_suggestion_for_an_account_the_person_picked() -> None:
  p = account_proposal(
    {"id": "account:6570", "source": "manual", "account": "6570", "label": "x", "category": "expense_bank_fees", "vat_treatment": "exempt", "amount": -5}
  )
  assert "proposal_id" not in categorize_body_for(p)


# ── categorizeArgsFor ────────────────────────────────────────────────────────────────────────────────────────────


@PROPOSAL_HEAD
def test_categorize_args_hands_an_agent_the_booking_arguments_plus_the_proposal_id() -> None:
  p = account_proposal(
    {"id": "assistant:tx-1", "source": "assistant", "account": "6570", "label": "x", "category": "expense_bank_fees", "vat_treatment": "exempt", "amount": -5}
  )
  assert head("categorize_args_for")(p) == {
    "category": "expense_bank_fees",
    "account_override": "6570",
    "vat_treatment": "exempt",
    "proposal_id": "assistant:tx-1",
  }


@PROPOSAL_HEAD
def test_categorize_args_spells_a_reverse_charge_with_a_basis_box_the_way_categorize_transaction_takes_it() -> None:
  categorize_args_for = head("categorize_args_for")
  base = {
    "id": "assistant:tx-1",
    "source": "assistant",
    "account": "5420",
    "label": "x",
    "category": "expense_software",
    "vat_treatment": "reverse_charge",
    "amount": -200,
  }
  assert categorize_args_for(account_proposal({**base, "reverse_charge_kind": "non_eu_services"}))["vat_treatment"] == "reverse_charge_non_eu_services"
  assert categorize_args_for(account_proposal({**base, "reverse_charge_kind": "eu_services"}))["vat_treatment"] == "reverse_charge_eu_services"
  assert categorize_args_for(account_proposal(base))["vat_treatment"] == "reverse_charge"


@PROPOSAL_HEAD
def test_categorize_args_hands_an_agent_no_arguments_for_a_counterpart_whose_moms_is_unknown() -> None:
  categorize_args_for = head("categorize_args_for")
  p = counterpart(
    name_sv="Forradshyra",
    name_en="Forradshyra",
    debit_account="5010",
    confidence=0.75,
    requires_review=True,
    vat_treatment=None,
    vat_unknown=True,
    seen_count=7,
  )
  assert categorize_args_for(p) is None
  # A box the assistant's read disputes is still said after the unknown moms.
  disputed = {**p, "read_reverse_charge_kind": "non_eu_services", "line_pattern": [{"account": "2641", "type": "vat", "side": "debit"}]}
  assert "assistentens läsning säger att säljaren finns utomlands" in why_text_sv(disputed)
  known = categorize_args_for({**p, "vat_unknown": None, "requires_review": False})
  assert contains(known, account_override="5010", vat_treatment="exempt")
  assert why_text_sv(p) == (
    "Bokförd så 7 gånger tidigare, men momsen på motpartens bokningar är inte 25, 12 eller 6 % av beloppet och går inte "
    + "att föreslå: bokför momsen som underlaget anger (vat_amount), inte som momsfri"
  )


@TEMPLATES_HEAD
@PROPOSAL_HEAD
def test_categorize_args_spells_the_box_a_catalog_template_books() -> None:
  # accounted#37: an agent books a non-EU template in ruta 22.
  categorize_args_for = head("categorize_args_for")
  assert categorize_args_for(proposal_from_template(template("it_saas_non_eu"), "catalog"))["vat_treatment"] == "reverse_charge_non_eu_services"
  assert categorize_args_for(proposal_from_template(template("it_saas_eu"), "catalog"))["vat_treatment"] == "reverse_charge"


# ── categorizeBodyFor: the body the preview shows and the booking posts ───────────────────────────────────────────


def test_preview_body_names_a_catalog_template_by_id() -> None:
  assert contains(categorize_body_for(proposal_from_template(STRIPE, "catalog")), is_business=True, template_id=STRIPE["id"])


def test_preview_body_books_an_account_on_the_category_path_with_the_explicit_vat() -> None:
  p = account_proposal(
    {"id": "a", "source": "assistant", "account": "6071", "label": "x", "category": "expense_representation", "vat_treatment": "reduced_12", "amount": -45}
  )
  assert contains(categorize_body_for(p), category="expense_representation", account_override="6071", vat_treatment="reduced_12")


def test_preview_body_books_a_counterpart_pattern_by_its_template_on_its_own_lines() -> None:
  p = counterpart(line_pattern=[{"account": "6211", "type": "business", "share": 1}])
  assert contains(categorize_body_for(p), is_business=True, counterparty_template_id="abc")
  assert "account_override" not in categorize_body_for(p)


# ── whyKeyFor, whyTextSv, slateAccount ───────────────────────────────────────────────────────────────────────────


def test_why_key_names_the_evidence_per_source() -> None:
  assert why_key_for({"source": "rule"}) == {"key": "rec_why_rule"}
  assert why_key_for({"source": "counterparty", "seen_count": 4}) == {"key": "rec_why_counterparty", "values": {"count": 4}}
  assert why_key_for({"source": "assistant", "has_underlag": True}) == {"key": "rec_why_assistant_doc"}
  assert why_key_for({"source": "manual"}) == {"key": "rec_why_manual"}


@PROPOSAL_HEAD
def test_why_text_sv_tells_an_agent_when_a_counterpart_match_is_contested() -> None:
  seen = {"source": "counterparty", "seen_count": 1}
  assert why_text_sv(seen) == "Bokförd så 1 gång tidigare"
  assert why_text_sv({**seen, "contested": True}) == "Bokförd så 1 gång tidigare, men matchningen är svag och assistentens läsning av raden bokför annorlunda"


@PROPOSAL_HEAD
def test_slate_account_is_the_first_business_line_of_a_learned_pattern_otherwise_the_leg_that_is_not_the_bank() -> None:
  slate_account = head("slate_account")
  assert slate_account({"debit_account": "5420", "credit_account": "1930"}) == "5420"
  pattern = [{"account": "2641", "type": "vat", "side": "debit", "ratio": 0.2}, {"account": "6211", "type": "business", "side": "debit", "ratio": 0.8}]
  assert slate_account({"debit_account": "1930", "credit_account": "1930", "line_pattern": pattern}) == "6211"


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
    "account_override": MOBILE["debit_account"],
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
