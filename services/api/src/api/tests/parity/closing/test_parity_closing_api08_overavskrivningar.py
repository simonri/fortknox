"""Golden parity of the överavskrivningar calculation and the entry it proposes (recorded by
docs/port/tools/parity/record_closing_api08_overavskrivningar.py)."""

import asyncio
from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest
from api.closing import depreciation_postings, overavskrivningar, repository, tax_depreciation_election
from api.reports import service as reports

type Row = dict[str, Any]


def test_the_calculation(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
  books: Row = {}

  def plant(module: Any, name: str, answer: Callable[[], Any]) -> None:
    async def read(*_: Any, **__: Any) -> Any:
      return answer()

    monkeypatch.setattr(module, name, read)

  plant(reports, "generate_trial_balance", lambda: {"rows": books["trial_balance"]})
  plant(overavskrivningar, "list_assets", lambda: books["assets"])
  plant(repository, "fiscal_period_spans", lambda: books["fiscal_periods"])
  plant(tax_depreciation_election, "load_tax_depreciation_view", lambda: books["election"])
  plant(
    depreciation_postings,
    "propose_annual_postings",
    lambda: {"items": [{"asset": asset, "existingJournalEntryId": "entry" if asset["posted"] else None} for asset in books["assets"]]},
  )
  answered: Counter[str] = Counter()

  def calculate(case: Row) -> Any:
    books.clear()
    books.update(case)
    input_ = {"session": None, "company_id": None, "fiscal_period": case["fiscal_period"], "entity_type": case["entity_type"]}
    result = asyncio.run(overavskrivningar.calculate_overavskrivningar(input_))
    answered[result.get("warning") or f"{result['status']} {result.get('selectedRule')}"] += 1
    return result

  assert_parity(calculate, parity_fixture("closing/overavskrivningar.expected.json.gz"), signed_zero=False)
  # Every warning, both rules and the not applicable year are among the cases.
  assert len(answered) == 10
  assert min(answered.values()) >= 5


def test_the_entry(assert_parity: Callable[..., None], parity_fixture: Callable[..., Any]) -> None:
  def propose(amount: Any, category: str | None, computation: Row | None) -> Any:
    return overavskrivningar.propose_overavskrivningar({"additionalAmount": amount, "category": category, "computation": computation})

  assert_parity(propose, parity_fixture("closing/overavskrivningar_entry.expected.json.gz"), signed_zero=False)
