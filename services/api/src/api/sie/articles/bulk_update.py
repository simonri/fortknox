"""The merge-updates of an article import as upsert statements (port of src/lib/import/articles/bulk-update.ts)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID


@dataclass(slots=True)
class PlannedArticleUpdate:
  """The merged fields for one existing article, and the file rows (row_index, name) that named it."""

  id: str
  merged: dict[str, Any]
  rows: list[tuple[int, str]]


@dataclass(frozen=True, slots=True)
class ArticleUpsertRow:
  planned: PlannedArticleUpdate
  payload: dict[str, Any]


def plan_article_upserts(
  updates: Iterable[PlannedArticleUpdate], snapshot: Mapping[str, Mapping[str, Any]], company_id: UUID | str, slice_size: int
) -> tuple[list[list[ArticleUpsertRow]], list[PlannedArticleUpdate]]:
  """planArticleUpserts: the updates grouped by the fields they set, so that no statement sets a field a row does not
  carry, in slices of at most `slice_size`; and the updates to write row by row.

  The insert half of an upsert needs the columns without a default (company, owner, name). They come from the undo
  snapshot, so the statement writes back what is stored. An article the snapshot does not hold (removed since the match)
  is written row by row: a plain update then fails for that row alone, where an upsert would create it again."""
  groups: dict[tuple[str, ...], list[ArticleUpsertRow]] = {}
  row_by_row: list[PlannedArticleUpdate] = []
  for planned in updates:
    stored = snapshot.get(planned.id)
    if stored is None or stored.get("company_id") != str(company_id) or not isinstance(stored.get("user_id"), str) or not isinstance(stored.get("name"), str):
      row_by_row.append(planned)
      continue
    payload = {"id": planned.id, "company_id": str(company_id), "user_id": stored["user_id"], "name": stored["name"], **planned.merged}
    groups.setdefault(tuple(sorted(payload)), []).append(ArticleUpsertRow(planned, payload))
  slices = [group[i : i + slice_size] for group in groups.values() for i in range(0, len(group), slice_size)]
  return slices, row_by_row
