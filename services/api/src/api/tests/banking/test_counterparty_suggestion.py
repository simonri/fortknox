"""Port of src/lib/transactions/__tests__/counterparty-suggestion.test.ts (5): build_counterparty_suggestion
(api.transactions.category_suggestions) and the proposal helpers the review dialog books it through
(api.bookkeeping.proposal).

The "Tidigare motparter" suggestion is the only input the review dialog has about a learned counterparty: there is
no catalog template to look up by id. Anything missing here surfaces as an undefined field in the dialog.
"""

from typing import Any

from api.bookkeeping.counterparty_templates import is_counterparty_template_id
from api.bookkeeping.proposal import categorize_body_for, preview_input_for
from api.transactions.category_suggestions import build_counterparty_suggestion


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


def test_previews_and_books_as_the_learned_counterpart_never_as_a_bare_category() -> None:
  # Exactly the reported case: a Bankavgift line, a "Fee" counterparty with four prior bookings. The review previews
  # the learned pair on the legacy counterparty path and books through the counterparty rule id.
  s = build_counterparty_suggestion(make_template(), 0.9)
  preview = preview_input_for(s, {"amount": -100, "amountSek": -100})
  assert {k: preview[k] for k in ("templateDebitAccount", "templateCreditAccount", "counterpartyLegacy")} == {
    "templateDebitAccount": "6570",
    "templateCreditAccount": "1930",
    "counterpartyLegacy": True,
  }
  assert categorize_body_for(s) == {"is_business": True, "counterparty_template_id": "11111111-1111-1111-1111-111111111111"}
