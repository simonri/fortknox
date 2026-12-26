"""The complete note on anläggningstillgångar of ixbrl_inputs.py ties to the books written out by hand. What the document prints and
tags of it is fixed-asset-note.test.ts (closing.api.12)."""

from api.annual_report.k2_fixed_asset_note import fixed_asset_opening_carrying
from api.tests.annual_report.ixbrl_inputs import (
  COMPLETE_NOTE_BOOKS,
  COMPLETE_NOTE_POST,
  K3_EQUITY_PREVIOUS_YEAR,
  complete_fixed_asset_tables,
  generate,
  make_complete_fixed_asset_note_input,
  make_input,
  make_k3_input,
)


def test_the_complete_note_rolls_forward_to_the_books_and_holds_no_zero() -> None:
  (table,) = complete_fixed_asset_tables()
  assert table["post"] == COMPLETE_NOTE_POST
  amounts = {row["key"]: row["amount"] for block in table["blocks"] for row in block["rows"]}
  assert all(amounts.values())
  assert len(amounts) == 23
  for at, books in COMPLETE_NOTE_BOOKS.items():
    assert {block: amounts[f"{block}.{at}"] for block in books} == books


def test_the_complete_notes_input_balances_and_the_note_is_its_post() -> None:
  ixbrl = make_complete_fixed_asset_note_input()
  assert ixbrl["totals"].tillgangar == ixbrl["totals"].eget_kapital_skulder
  (table,) = ixbrl["noter"][-1]["fixed_assets"]
  post = ixbrl["br"][COMPLETE_NOTE_POST]
  assert (post.current, post.previous) == (table["carrying"], fixed_asset_opening_carrying(table)) == (2_926_500, 2_020_000)
  assert generate(ixbrl)["warnings"] == generate(make_input())["warnings"]


def test_the_k3_equity_of_the_previous_year_closes_where_the_year_opens() -> None:
  posts = K3_EQUITY_PREVIOUS_YEAR["posts"]
  assert all(post["opening"] + sum(post["movements"].values()) == post["closing"] for post in posts)
  opening = {post["concept"]: post["opening"] for post in make_k3_input()["k3"]["equity"]["posts"]}
  assert {post["concept"]: post["closing"] for post in posts} == opening
