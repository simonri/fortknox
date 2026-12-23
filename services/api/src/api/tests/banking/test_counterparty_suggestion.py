"""Port of src/lib/transactions/__tests__/counterparty-suggestion.test.ts (11): build_counterparty_suggestion
(api.transactions.category_suggestions) and the proposal helpers the review dialog books it through
(api.bookkeeping.proposal).

The "Tidigare motparter" suggestion is the only input the review dialog has about a learned counterparty: there is
no catalog template to look up by id. Anything missing here surfaces as an undefined field in the dialog.

The cases of the f55bc8614 pin are strict behind_pin: on category-suggestions.ts (banking.delta.17, whose options are
assumed as the keywords amount, entity_type, vat_registered and direction_mismatch) and on bookkeeping's proposal.ts.
"""

from typing import Any

from api.bookkeeping.counterparty_templates import is_counterparty_template_id
from api.bookkeeping.proposal import categorize_body_for
from api.tests.port_manifest import behind_pin
from api.transactions.category_suggestions import build_counterparty_suggestion

suggestions_head = behind_pin("files", "src/lib/transactions/category-suggestions.ts", "the row and the template's moms and version")
proposal_head = behind_pin("files", "src/lib/bookkeeping/proposal.ts", "categorizeBodyFor names the proposal it books")


def make_template(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "11111111-1111-1111-1111-111111111111",
    "user_id": None,
    "company_id": "22222222-2222-2222-2222-222222222222",
    "counterparty_name": "fee",
    "counterparty_aliases": [],
    "debit_account": "6570",
    "credit_account": "1930",
    "vat_treatment": None,
    "vat_account": None,
    "category": None,
    "line_pattern": None,
    "occurrence_count": 4,
    "confidence": 0.8,
    "last_seen_date": "2026-07-01",
    "source": "sie_import",
    "is_active": True,
    "mode": "propose",
    "corrections": 0,
    "paused_at": None,
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-07-01T00:00:00Z",
    **overrides,
  }


def unknown_moms(**overrides: Any) -> dict[str, Any]:
  return make_template(debit_account="5010", vat_treatment="unknown", vat_account="2641", **overrides)


def test_carries_the_accounts_the_review_dialog_needs_to_seed_its_form() -> None:
  s = build_counterparty_suggestion(make_template(), 0.9)
  assert s["debit_account"] == "6570"
  assert s["credit_account"] == "1930"
  assert is_counterparty_template_id(s["template_id"]) is True
  assert s["name_sv"] == "Fee"
  assert s["description_sv"] == "4 tidigare bokföringar"
  assert s["source"] == "counterparty"
  assert s["seen_count"] == 4


def test_carries_the_learned_vat_treatment_so_the_preview_matches_the_booking() -> None:
  s = build_counterparty_suggestion(make_template(debit_account="5420", vat_treatment="standard_25", vat_account="2641"), 0.9)
  assert s["vat_treatment"] == "standard_25"


def test_passes_a_multi_line_pattern_through_untouched() -> None:
  pattern = [
    {"account": "5010", "side": "debit", "type": "business", "ratio": 1},
    {"account": "2641", "side": "debit", "type": "vat", "vat_rate": 0.25},
  ]
  s = build_counterparty_suggestion(make_template(line_pattern=pattern), 0.9)
  assert s["line_pattern"] == pattern


def test_normalises_an_empty_dimension_bag_to_null() -> None:
  assert build_counterparty_suggestion(make_template(default_dimensions={}), 0.9)["default_dimensions"] is None
  assert build_counterparty_suggestion(make_template(default_dimensions={"1": "KS01"}), 0.9)["default_dimensions"] == {"1": "KS01"}


@proposal_head
def test_previews_and_books_as_the_learned_counterpart_never_as_a_bare_category() -> None:
  # Exactly the reported case: a Bankavgift line, a "Fee" counterparty with four prior bookings. The review previews,
  # and the booking posts, the one body that names the counterparty rule: the learned pair, never a category.
  s = build_counterparty_suggestion(make_template(), 0.9)
  assert (s["debit_account"], s["credit_account"]) == ("6570", "1930")
  assert categorize_body_for(s) == {
    "is_business": True,
    "counterparty_template_id": "11111111-1111-1111-1111-111111111111",
    "proposal_id": s["template_id"],
  }


@suggestions_head
def test_names_the_version_of_the_rule_that_proposes_it_and_nothing_before_the_column_exists() -> None:
  assert build_counterparty_suggestion(make_template(version=3), 0.9)["template_version"] == 3
  assert "template_version" not in build_counterparty_suggestion(make_template(), 0.9)
  on_row = build_counterparty_suggestion(unknown_moms(version=2), 0.9, amount=-725, entity_type="aktiebolag", vat_registered=True)
  assert on_row["template_version"] == 2


@suggestions_head
def test_a_template_whose_moms_is_unknown_is_never_offered_as_momsfri_no_treatment_flagged_reviewed() -> None:
  s = build_counterparty_suggestion(unknown_moms(occurrence_count=7), 0.75)
  assert (s["vat_treatment"], s["vat_unknown"], s["requires_review"]) == (None, True, True)


@suggestions_head
def test_on_a_row_a_template_whose_moms_is_unknown_is_proposed_on_its_account_so_the_review_books_the_underlags_moms() -> None:
  s = build_counterparty_suggestion(unknown_moms(occurrence_count=7, mode="auto"), 0.9, amount=-725, entity_type="aktiebolag", vat_registered=True)
  # An account booking: the dialog shows the moms and offers the document's; the template's own replay has no moms line
  # for unknown moms.
  assert {k: s["booking"][k] for k in ("kind", "account", "vat_treatment")} == {"kind": "account", "account": "5010", "vat_treatment": "standard_25"}
  assert (s["source"], s["vat_unknown"], s["requires_review"], s["seen_count"], s["debit_account"]) == ("counterparty", True, True, 7, "5010")
  body = categorize_body_for(s)
  assert (body["account_override"], body["vat_treatment"]) == ("5010", "standard_25")
  assert "counterparty_template_id" not in body
  assert categorize_body_for(s, {"vatAmount": 125})["vat_amount"] == 125


@suggestions_head
def test_an_unknown_moms_counterpart_on_a_refund_keeps_saying_it_is_a_refund() -> None:
  s = build_counterparty_suggestion(unknown_moms(occurrence_count=3), 0.9, amount=725, vat_registered=True, direction_mismatch=True)
  assert (s["direction_mismatch"], s["vat_unknown"], s["credit_account"]) == (True, True, "5010")
  assert "trolig återbetalning" in s["description_sv"]


@suggestions_head
def test_a_company_known_not_to_be_vat_registered_books_no_moms_its_unknown_moms_template_stays_the_template_unflagged() -> None:
  s = build_counterparty_suggestion(unknown_moms(), 0.9, amount=-725, vat_registered=False)
  assert s["booking"]["kind"] == "counterparty"
  assert "vat_unknown" not in s
  assert s["requires_review"] is False


def test_a_template_without_moms_or_at_a_rate_carries_no_unknown_flag() -> None:
  assert "vat_unknown" not in build_counterparty_suggestion(make_template(), 0.9)
  assert "vat_unknown" not in build_counterparty_suggestion(make_template(vat_treatment="standard_25", vat_account="2641"), 0.9)
