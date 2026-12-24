"""Port of src/lib/transactions/__tests__/propose-box-dispute.test.ts (19).

accounted#37: the assistant's read says a software vendor's purchase is a service from outside the EU (ruta 22, 4531), while
the company's learned counterpart books it as an EU service (ruta 21, 4535), the default a counterpart learned as one pair
always books. Settled counterparts (three bookings or more) used to book straight from the row in the EU box.

What the review and the why make of the mark is bookkeeping's proposal.ts: strict behind_pin on it."""

from typing import Any

from api.bookkeeping import proposal
from api.bookkeeping.booking_templates import get_template_by_id
from api.bookkeeping.proposal import account_proposal, categorize_body_for, proposal_from_template, why_text_sv
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.tests.port_manifest import behind_pin
from api.transactions import propose
from api.transactions.category_suggestions import build_counterparty_suggestion, row_proposal
from api.transactions.direct_booking import books_without_review

REVIEW = behind_pin("files", "src/lib/bookkeeping/proposal.ts", "reverseChargeBoxDispute and inReverseChargeBox, what the review and the why say")

NON_EU = {"vat_treatment": "reverse_charge", "reverse_charge_kind": "non_eu_services"}
EU = {"vat_treatment": "reverse_charge", "reverse_charge_kind": "eu_services"}


def dispute(proposals: list[dict[str, Any]], read: dict[str, Any]) -> list[dict[str, Any]]:
  return propose.dispute_reverse_charge_box(proposals, read)  # type: ignore[attr-defined,no-any-return]


def box_dispute(p: dict[str, Any]) -> Any:
  return proposal.reverse_charge_box_dispute(p)  # type: ignore[attr-defined]


def in_box(p: dict[str, Any], kind: str, amount: Any, entity_type: str | None = None) -> Any:
  return proposal.in_reverse_charge_box(p, kind, amount, entity_type)  # type: ignore[attr-defined]


def counterpart(**template: Any) -> dict[str, Any]:
  values = {
    "counterparty_name": "openai",
    "debit_account": "5420",
    "vat_treatment": "reverse_charge",
    "vat_account": None,
    "occurrence_count": 7,
    "mode": "propose",
    **template,
  }
  return build_counterparty_suggestion(make_categorization_template(**values), 0.95)


def pattern(basis: str, *costs: tuple[str, float]) -> list[dict[str, Any]]:
  """An SIE-learned pattern: the cost line and the basis pair beside it."""
  return [
    *({"account": a, "type": "business", "side": "debit", "ratio": r, "dimensions": {"1": "KS01"}} for a, r in costs or (("5420", 1),)),
    {"account": basis, "type": "business", "side": "debit", "ratio": 1},
    {"account": "4598", "type": "business", "side": "credit", "ratio": 1},
  ]


def catalog(template_id: str, confidence: float = 1, source: Any = "catalog") -> dict[str, Any]:
  template = get_template_by_id(template_id)
  assert template is not None
  return proposal_from_template(template, source, confidence)


class TestDisputeReverseChargeBox:
  @REVIEW
  def test_sends_a_settled_counterpart_to_review_when_the_read_names_another_box(self) -> None:
    cp = counterpart()
    assert books_without_review(cp) is True
    [out] = dispute([cp], NON_EU)
    assert out["read_reverse_charge_kind"] == "non_eu_services"
    assert box_dispute(out) == {"proposal": "eu_services", "read": "non_eu_services"}
    # Still the row's recommendation, so Bokför opens the review on it.
    assert row_proposal([out]) is out
    assert books_without_review(out) is False

  def test_also_stops_a_counterpart_on_auto_and_a_mapping_rule_of_the_companys_own(self) -> None:
    [auto] = dispute([counterpart(mode="auto", occurrence_count=1)], NON_EU)
    assert books_without_review(auto) is False
    rule = {**catalog("it_saas_eu", 0.9, "rule"), "rule_own": True}
    assert books_without_review(rule) is True
    [disputed] = dispute([rule], NON_EU)
    assert books_without_review(disputed) is False

  def test_books_as_before_when_the_read_names_the_same_box(self) -> None:
    [out] = dispute([counterpart()], EU)
    assert "read_reverse_charge_kind" not in out
    assert books_without_review(out) is True

  def test_books_as_before_when_the_read_names_no_box(self) -> None:
    cp = counterpart()
    for read in (
      {"vat_treatment": "reverse_charge", "reverse_charge_kind": None},
      {"vat_treatment": "reverse_charge"},
      {"vat_treatment": "standard_25", "reverse_charge_kind": None},
      {"vat_treatment": None, "reverse_charge_kind": None},
    ):
      [out] = dispute([cp], read)
      assert out is cp
      assert books_without_review(out) is True

  def test_leaves_a_proposal_that_books_neither_reverse_charge_nor_swedish_moms_alone(self) -> None:
    no_vat = counterpart(vat_treatment="exempt", vat_account=None)
    [out] = dispute([no_vat], NON_EU)
    assert out is no_vat
    assert books_without_review(out) is True

  def test_reads_a_learned_patterns_box_off_its_basis_account(self) -> None:
    non_eu = counterpart(vat_treatment=None, line_pattern=pattern("4531"))
    assert proposal.reverse_charge_boxes_of(non_eu) == ["non_eu_services"]  # type: ignore[attr-defined]
    assert "read_reverse_charge_kind" not in dispute([non_eu], NON_EU)[0]
    assert dispute([non_eu], EU)[0]["read_reverse_charge_kind"] == "eu_services"

  @behind_pin("files", "src/lib/bookkeeping/booking-templates.ts", "the catalog template of a seller outside the EU")
  def test_compares_a_catalog_template_by_the_box_its_supplier_type_books(self) -> None:
    out = dispute([catalog("it_saas_eu", 0.8), catalog("it_saas_non_eu", 0.8)], NON_EU)
    assert [p.get("read_reverse_charge_kind") for p in out] == ["non_eu_services", None]

  def test_never_marks_the_assistants_own_proposal(self) -> None:
    read = account_proposal(
      {
        "id": "assistant:tx-1",
        "source": "assistant",
        "account": "5420",
        "label": "Programvaror",
        "category": "expense_software",
        "vat_treatment": "reverse_charge",
        "reverse_charge_kind": "non_eu_services",
        "amount": -200,
      }
    )
    assert dispute([read], EU)[0] is read


class TestSwedishMomsOnAPurchaseTheReadPlacesAbroad:
  """crm#1498: a learned counterpart (or a catalog keyword) booked Google Ads and ChatGPT with Swedish ingående moms on 2641
  straight from the row, while the assistant's read had placed the seller abroad. The read's box now disputes the Swedish moms
  the way it disputes another box."""

  @staticmethod
  def swedish() -> dict[str, Any]:
    return counterpart(counterparty_name="google ads", debit_account="5910", vat_treatment="standard_25", vat_account="2641")

  @REVIEW
  def test_sends_a_settled_counterpart_with_swedish_moms_to_review_on_the_reads_box(self) -> None:
    cp = self.swedish()
    assert books_without_review(cp) is True
    [out] = dispute([cp], EU)
    assert out["read_reverse_charge_kind"] == "eu_services"
    assert box_dispute(out) == {"proposal": "swedish_vat", "read": "eu_services"}
    assert row_proposal([out]) is out
    assert books_without_review(out) is False
    # The review opens as reverse charge on the counterpart's own account.
    opened = in_box(out, "eu_services", -3000, "aktiebolag")
    assert opened["booking"] == {
      "kind": "account",
      "account": "5910",
      "vat_treatment": "reverse_charge",
      "category": "expense_other",
      "reverse_charge_kind": "eu_services",
    }
    assert box_dispute(opened) is None

  @REVIEW
  def test_reads_swedish_moms_off_a_learned_patterns_2641_line(self) -> None:
    cp = counterpart(
      vat_treatment=None,
      line_pattern=[
        {"account": "6540", "type": "business", "side": "debit", "ratio": 1},
        {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
      ],
    )
    [out] = dispute([cp], NON_EU)
    assert box_dispute(out) == {"proposal": "swedish_vat", "read": "non_eu_services"}
    assert books_without_review(out) is False

  @REVIEW
  def test_marks_the_catalogs_swedish_moms_template_too(self) -> None:
    [out] = dispute([catalog("it_saas_subscription", 0.9)], NON_EU)
    assert box_dispute(out) == {"proposal": "swedish_vat", "read": "non_eu_services"}

  def test_books_as_before_when_the_read_names_no_box_or_swedish_moms(self) -> None:
    cp = self.swedish()
    for vat in ("reverse_charge", "standard_25", "exempt"):
      [out] = dispute([cp], {"vat_treatment": vat, "reverse_charge_kind": None})
      assert out is cp
      assert books_without_review(out) is True

  def test_leaves_money_in_alone(self) -> None:
    refund = counterpart(debit_account="1930", credit_account="5420", vat_treatment="standard_25", vat_account="2641")
    assert dispute([refund], EU)[0] is refund

  @REVIEW
  def test_says_both_in_the_why_for_an_agent(self) -> None:
    [out] = dispute([self.swedish()], NON_EU)
    assert why_text_sv(out) == (
      "Bokförd så 7 gånger tidigare, men assistentens läsning säger att säljaren finns utomlands: omvänd skattskyldighet i ruta 22, "
      + "inte svensk moms. Svensk moms gäller bara om fakturan visar svensk moms och säljarens svenska momsregistreringsnummer"
    )


class TestInReverseChargeBoxTheReviewOpenedOnTheReadsBox:
  @REVIEW
  def test_books_a_one_pair_counterpart_on_its_account_in_the_reads_box_keeping_where_it_came_from(self) -> None:
    [cp] = dispute([counterpart(default_dimensions={"1": "KS02"})], NON_EU)
    opened = in_box(cp, "non_eu_services", -200, "aktiebolag")
    assert opened["booking"] == {
      "kind": "account",
      "account": "5420",
      "vat_treatment": "reverse_charge",
      "category": "expense_other",
      "reverse_charge_kind": "non_eu_services",
    }
    assert (opened["source"], opened["seen_count"], opened["default_dimensions"]) == ("counterparty", 7, {"1": "KS02"})
    assert "read_reverse_charge_kind" not in opened
    assert box_dispute(opened) is None
    body = categorize_body_for(opened)
    expected = {
      "account_override": "5420",
      "vat_treatment": "reverse_charge",
      "reverse_charge_kind": "non_eu_services",
      "proposal_id": cp["template_id"],
    }
    assert {key: body.get(key) for key in expected} == expected

  @REVIEW
  def test_takes_a_learned_patterns_one_cost_line_beside_its_basis_pair_with_its_dimensions(self) -> None:
    [cp] = dispute([counterpart(vat_treatment=None, line_pattern=pattern("4535"))], NON_EU)
    opened = in_box(cp, "non_eu_services", -200)
    booking = opened["booking"]
    assert (booking["kind"], booking["account"], booking["reverse_charge_kind"]) == ("account", "5420", "non_eu_services")
    assert opened["line_pattern"] is None
    assert opened["default_dimensions"] == {"1": "KS01"}

  @REVIEW
  def test_opens_a_pattern_with_several_cost_lines_as_it_is(self) -> None:
    cp = counterpart(vat_treatment=None, line_pattern=pattern("4535", ("5420", 0.5), ("6540", 0.5)))
    assert in_box(cp, "non_eu_services", -200) is None

  @REVIEW
  def test_books_a_catalog_template_on_its_own_account_in_the_reads_box(self) -> None:
    opened = in_box(catalog("it_saas_eu"), "non_eu_services", -200, "aktiebolag")
    assert opened["booking"] == {
      "kind": "account",
      "account": "5420",
      "vat_treatment": "reverse_charge",
      "category": "expense_software",
      "reverse_charge_kind": "non_eu_services",
    }


class TestTheBoxDisputeForAnAgent:
  @REVIEW
  def test_says_both_boxes_in_the_why(self) -> None:
    [cp] = dispute([counterpart()], NON_EU)
    assert why_text_sv(cp) == (
      "Bokförd så 7 gånger tidigare, men assistentens läsning lägger köpet i ruta 22, inte ruta 21: rätt ruta beror på vilket bolag som "
      + "fakturerar, se fakturan"
    )
