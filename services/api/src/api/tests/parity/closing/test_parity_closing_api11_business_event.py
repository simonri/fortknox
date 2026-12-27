"""Golden parity of the business event of a bokslutsdisposition (recorded by
docs/port/tools/parity/record_closing_api11_business_event.py)."""

from collections import Counter
from typing import Any

import pytest
from api.closing.dispositions_business_event import year_end_disposition_business_event
from api.settings import settings
from api.tests.parity.closing.test_parity_closing_api02 import _snake
from api.tests.parity.closing.test_parity_closing_api03_assets import _check


def test_the_event_of_every_disposition(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "RELEASE", "0123456789abcdef0123456789abcdef01234567")

  def event(given: dict[str, Any]) -> dict[str, Any]:
    return _snake(year_end_disposition_business_event(**given))

  results = _check("disposition_business_event", event)
  # 5 amounts and 3 link bases of each of the 7 kinds: only the särskild löneskatt is a personnel cost.
  assert Counter(result["category"] for result in results) == {"se.closing.appropriations": 90, "expense.personnel": 15}
