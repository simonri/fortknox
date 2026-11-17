"""Golden parity for populateTemplatesFromSieVouchers (bookkeeping.api.04), on real Postgres.

Recorded by docs/port/tools/parity/record_bookkeeping_counterparty.py (bookkeeping_counterparty_oracle.ts
populateCapture: the TS import against a supabase stand-in with no existing templates that keeps every insert
payload). Each case runs the port for a fresh company and compares the count and the rows it stored (learned
accounts, VAT inference, averaged and normalized line patterns, dimension bags, confidence, last_seen_date) with the
payloads Node inserted. The parity directory's conftest has no database, so this lives with the bookkeeping tests.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.counterparty_templates import populate_templates_from_sie_vouchers
from api.money import from_double
from api.tests.bookkeeping.counterparty_db import template_rows
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.pg import seed_company
from api.tests.parity.conftest import load_parity, parity_diff
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIELDS = (
  "counterparty_name",
  "counterparty_aliases",
  "debit_account",
  "credit_account",
  "vat_treatment",
  "vat_account",
  "category",
  "line_pattern",
  "default_dimensions",
  "occurrence_count",
  "confidence",
  "last_seen_date",
  "source",
)


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def _decimals(value: Any) -> Any:
  """A row as PostgREST JSON carried it, with each JSON number as the Decimal of its digits (the recording's form)."""
  if isinstance(value, bool) or value is None:
    return value
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _decimals(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_decimals(v) for v in value]
  return value


def _voucher(raw: dict[str, Any]) -> dict[str, Any]:
  day = raw["date"]
  return {**raw, "date": day.date() if isinstance(day, datetime) else day}


async def test_populate_matches_node(session: AsyncSession) -> None:
  fixture = load_parity("bookkeeping/counterparty_populate.expected.json.gz")
  failures: list[str] = []
  for i, case in enumerate(fixture.cases):
    vouchers = [_voucher(v) for v in case.args[0]]
    recency = case.args[1] if len(case.args) > 1 else None
    company = await seed_company(session)
    count = await populate_templates_from_sie_vouchers(session, company.company_id, vouchers, int(recency) if recency is not None else None)
    stored = sorted(({f: _decimals(r[f]) for f in FIELDS} for r in await template_rows(session, company.company_id)), key=lambda r: r["counterparty_name"])
    expected = sorted(({f: row.get(f) for f in FIELDS} for row in case.result["rows"]), key=lambda r: r["counterparty_name"])
    diffs = [] if count == case.result["count"] else [f"count {count} != {case.result['count']}"]
    diffs += parity_diff(stored, expected)
    if diffs:
      failures.append(f"case {i} ({case.args[0][0]['description'] if case.args[0] else '-'}): " + "; ".join(diffs[:5]))
  assert not failures, "\n".join(failures[:20])
  assert any(Decimal(r["confidence"]) == Decimal("0.93") for c in fixture.cases for r in c.result["rows"])  # the 38-of-40 case
