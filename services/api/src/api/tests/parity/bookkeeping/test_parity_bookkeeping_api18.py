"""bookkeeping.api.18 against Node (docs/port/tools/parity/record_bookkeeping_api18.py): a business event's
evidence (posting/evidence.ts), its categories (posting/categories.ts), the POSTING_EVENTS switch (posting/mode.ts) and the
read-side projection (posting/project.ts)."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import business_event_evidence, business_event_projection, posting_categories, posting_mode


def plain(value: Any) -> Any:
  """The fixture's JSON numbers as a producer hands them over: here none is money."""
  if isinstance(value, Decimal):
    return int(value) if value == value.to_integral_value() else float(value)
  if isinstance(value, dict):
    return {key: plain(item) for key, item in value.items()}
  if isinstance(value, list):
    return [plain(item) for item in value]
  return value


def exact(value: Any) -> Any:
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {key: exact(item) for key, item in value.items()}
  return value


@pytest.mark.parametrize(
  ("port", "name"),
  [
    (business_event_evidence.clean_business_event_evidence, "clean_business_event_evidence"),
    (business_event_evidence.jsonb_text_bytes, "jsonb_text_bytes"),
    (posting_categories.is_business_event_category, "is_business_event_category"),
    (posting_mode.posting_events_mode, "posting_events_mode"),
    (business_event_projection.project_business_event, "project_business_event"),
  ],
)
def test_matches_ts(parity_fixture: Any, assert_parity: Any, port: Callable[..., Any], name: str) -> None:
  assert_parity(lambda *args: exact(port(*map(plain, args))), parity_fixture(f"bookkeeping/api18_{name}.expected.json.gz"))
