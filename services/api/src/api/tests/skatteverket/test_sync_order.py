"""Port of src/lib/skatteverket/__tests__/sync-order.test.ts."""

from collections.abc import Mapping

import pytest
from api.skatteverket.sync_order import order_by_stalest_sync


@pytest.mark.parametrize(
  ("last_synced_at", "expected"),
  [
    # d has no row at all.
    pytest.param(
      {"a": "2026-08-23T01:00:00Z", "b": "2026-08-22T01:00:00Z", "c": None},
      ["c", "d", "b", "a"],
      id="never-synced companies first, then the longest-ago synced, ties stable",
    ),
    pytest.param({}, ["a", "b", "c", "d"], id="the incoming order when nothing is known"),
    pytest.param({"a": "not-a-date", "b": "2026-08-22T01:00:00Z"}, ["a", "c", "d", "b"], id="an unparseable timestamp is never synced"),
  ],
)
def test_order_by_stalest_sync(last_synced_at: Mapping[str, str | None], expected: list[str]) -> None:
  work = [(company_id, "u") for company_id in "abcd"]
  assert [company_id for company_id, _ in order_by_stalest_sync(work, last_synced_at, lambda item: item[0])] == expected
