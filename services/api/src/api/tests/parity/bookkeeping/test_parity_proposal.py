"""api.bookkeeping.proposal against lib/bookkeeping/proposal.ts at f55bc8614, recorded by
docs/port/tools/parity/record_bookkeeping_proposal.py: what every pure function says about seeded proposals of each
source and booking kind, the category of an account, and catalog templates as proposals."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.bookkeeping import proposal
from api.bookkeeping.booking_templates import get_template_by_id


def _describe(p: Mapping[str, Any], ctx: Mapping[str, Any]) -> dict[str, Any]:
  amount, kind, entity_type = ctx["amount"], ctx["kind"], ctx["entityType"]
  return {
    "hue": proposal.proposal_hue(p),
    "slate": proposal.slate_account(p),
    "kindOf": proposal.reverse_charge_kind_of(p),
    "boxes": proposal.reverse_charge_boxes_of(p),
    "swedish": proposal.books_swedish_input_vat(p),
    "dispute": proposal.reverse_charge_box_dispute(p),
    "inBox": proposal.in_reverse_charge_box(p, kind, amount, entity_type),
    "unknownVat": proposal.with_unknown_vat(p),
    "withAccount": proposal.with_account(p, ctx["account"], ctx["vat"], amount, ctx["label"], ctx["lastKind"]),
    "withKind": proposal.with_reverse_charge_kind(p, kind, amount),
    "body": proposal.categorize_body_for(p, {"dimensions": {"6": "P1"}, "vatAmount": Decimal("12.5"), "inboxItemId": "inbox-1"}),
    "args": proposal.categorize_args_for(p, entity_type),
    "whyKey": proposal.why_key_for(p),
    "why": proposal.why_text_sv(p),
  }


def _category(account: str, entity_type: str, carried: str, amount: Any) -> dict[str, str]:
  return {"forAccount": proposal.category_for_account(account, entity_type), "carried": proposal.carried_category(carried, account, amount)}


def _from_template(template_id: str) -> dict[str, Any]:
  template = get_template_by_id(template_id)
  assert template is not None
  return proposal.proposal_from_template(template, "catalog", Decimal("0.8"))  # type: ignore[arg-type]


def test_booking_proposals_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_describe, parity_fixture("bookkeeping/booking_proposals.expected.json.gz"))


def test_booking_proposal_categories_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_category, parity_fixture("bookkeeping/booking_proposal_categories.expected.json.gz"))


def test_booking_proposal_templates_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_from_template, parity_fixture("bookkeeping/booking_proposal_templates.expected.json.gz"))
