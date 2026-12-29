"""Port of src/lib/import/articles/__tests__/bulk-update.test.ts (crm#1383): the merge-updates of an article import as
upsert statements."""

from typing import Any

from api.sie.articles.bulk_update import PlannedArticleUpdate, plan_article_upserts


def _planned(article_id: str, **merged: Any) -> PlannedArticleUpdate:
  return PlannedArticleUpdate(id=article_id, merged=merged, rows=[(2, str(merged.get("name", article_id)))])


def _stored(article_id: str, **extra: Any) -> dict[str, Any]:
  return {"id": article_id, "company_id": "company-1", "user_id": "owner-1", "name": f"Stored {article_id}", "price_excl_vat": 1, **extra}


def test_puts_updates_that_change_the_same_fields_in_one_statement_with_the_stored_identity_columns() -> None:
  updates = [_planned("a", name="Skruv", price_excl_vat=10), _planned("b", name="Mutter", price_excl_vat=20)]
  slices, row_by_row = plan_article_upserts(updates, {"a": _stored("a"), "b": _stored("b")}, "company-1", 500)
  assert row_by_row == []
  assert [[row.payload for row in part] for part in slices] == [
    [
      {"id": "a", "company_id": "company-1", "user_id": "owner-1", "name": "Skruv", "price_excl_vat": 10},
      {"id": "b", "company_id": "company-1", "user_id": "owner-1", "name": "Mutter", "price_excl_vat": 20},
    ]
  ]


def test_never_sets_a_field_a_row_does_not_carry() -> None:
  updates = [_planned("a", name="Skruv", price_excl_vat=10), _planned("b", name="Mutter", ean="7310000000000")]
  slices, _ = plan_article_upserts(updates, {"a": _stored("a"), "b": _stored("b")}, "company-1", 500)
  assert len(slices) == 2
  assert all(len({tuple(sorted(row.payload)) for row in part}) == 1 for part in slices)
  assert "price_excl_vat" not in slices[1][0].payload


def test_keeps_the_stored_name_when_the_file_does_not_change_it() -> None:
  slices, _ = plan_article_upserts([_planned("a", price_excl_vat=10)], {"a": _stored("a")}, "company-1", 500)
  assert slices[0][0].payload["name"] == "Stored a"
  assert slices[0][0].payload["price_excl_vat"] == 10


def test_slices_a_group_at_the_slice_size_in_order() -> None:
  updates = [_planned(f"id-{i}", name=f"A {i}", price_excl_vat=i + 1) for i in range(1200)]
  slices, _ = plan_article_upserts(updates, {u.id: _stored(u.id) for u in updates}, "company-1", 500)
  assert [len(part) for part in slices] == [500, 500, 200]
  assert [row.planned.id for part in slices for row in part] == [u.id for u in updates]


def test_leaves_an_article_the_snapshot_does_not_hold_or_holds_for_another_company_to_a_plain_update() -> None:
  a, b = _planned("a", name="Borttagen", price_excl_vat=10), _planned("b", name="Annan", price_excl_vat=10)
  slices, row_by_row = plan_article_upserts([a, b], {"b": _stored("b", company_id="company-2")}, "company-1", 500)
  assert slices == []
  assert row_by_row == [a, b]
