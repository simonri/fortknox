"""The VAT filing record and momsredovisning operations run their services (lib/operations/vat-filings.ts, vat-settlement.ts). Accounted
tests them through its MCP tools (vat-filing-tools.test.ts), the executors (vat-filing-executors.test.ts, agent.api.12) and the v1 doors
(vat-settlement.test.ts, public_api.api.10); what each operation says of itself and accepts is pinned to Accounted in
tests/parity/agent/test_parity_agent_api11_part2.py."""

from typing import Any

import pytest
import pytest_asyncio
from api.operations.vat_filings import VAT_FILINGS_LIST, VAT_FILINGS_MARK, VAT_FILINGS_UNMARK, books_lock_offer
from api.operations.vat_settlement import REPORTS_VAT_SETTLEMENT_PROPOSAL, VAT_BOOK_SETTLEMENT
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.operations.door import Door
from api.tests.reports.conftest import Books, accounted_sql, books
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["accounted_sql", "books"]

Q1 = {"period_type": "quarterly", "year": 2026, "period": 1}
FILED = {**Q1, "filed_on": "2026-05-10"}


@pytest_asyncio.fixture
async def door(books: Books, accounted_sql: None, monkeypatch: pytest.MonkeyPatch) -> Door:
  """A quarter with 2 500,75 of output VAT and 1 000,50 of input VAT."""
  fake_engine_owner_stubs(monkeypatch)
  await books.settings(entity_type="aktiebolag", fiscal_year_start_month=1, vat_registered=True)
  await books.accounts(k2611="Utgående moms", k2641="Ingående moms", k2650="Redovisningskonto för moms", k3740="Öresutjämning")
  await books.verifikat("2026-02-10", ("1930", "11503.25", 0), ("2641", "1000.5", 0), ("2611", 0, "2500.75"), ("3001", 0, 10003))
  return Door(books.session, books.company_id, books.user_id)


async def lock_through(door: Door, day: str) -> None:
  await door.session.execute(
    text("UPDATE company_settings SET bookkeeping_locked_through = CAST(:d AS text)::date WHERE company_id = :c"), {"d": day, "c": door.company_id}
  )


async def entries(door: Door) -> int:
  return (await door.session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": door.company_id})).scalar_one()


class TestVatFilings:
  async def test_mark_list_and_unmark(self, door: Door) -> None:
    assert (await door.call(VAT_FILINGS_LIST, {})).data == {"filings": []}
    marked = await door.call(VAT_FILINGS_MARK, {**FILED, "reference": " ABC123 "})
    assert (marked.ok, marked.created) == (True, True)
    record = {key: marked.data[key] for key in ("tax_period", "period_start", "period_end", "filed_on", "source", "reference")}
    assert record == {
      "tax_period": "2026-Q1",
      "period_start": "2026-01-01",
      "period_end": "2026-03-31",
      "filed_on": "2026-05-10",
      "source": "manual",
      "reference": "ABC123",
    }
    # Omitting the reference keeps it, null clears it.
    again = await door.call(VAT_FILINGS_MARK, {**FILED, "filed_on": "2026-05-11"})
    assert (again.created, again.data["created"], again.data["reference"], again.data["filed_on"]) == (False, False, "ABC123", "2026-05-11")
    assert (await door.call(VAT_FILINGS_MARK, {**FILED, "reference": None})).data["reference"] is None

    (listed,) = (await door.call(VAT_FILINGS_LIST, {})).data["filings"]
    assert listed["deadline_id"] == marked.data["deadline_id"]
    assert listed["changed_after_filing"] is None

    preview = await door.call(VAT_FILINGS_UNMARK, Q1, dry_run=True)
    assert set(preview.preview) == {"would_unmark", "current"}
    assert len((await door.call(VAT_FILINGS_LIST, {})).data["filings"]) == 1
    assert (await door.call(VAT_FILINGS_UNMARK, Q1)).data == {"deadline_id": marked.data["deadline_id"], "unmarked": True}
    assert (await door.call(VAT_FILINGS_LIST, {})).data == {"filings": []}

  async def test_the_list_says_what_changed_since_the_filing(self, door: Door, books: Books) -> None:
    await door.call(VAT_FILINGS_MARK, FILED)
    late = await books.verifikat("2026-03-05", ("1930", 1250, 0), ("2611", 0, 250), ("3001", 0, 1000), committed_at="2026-06-01T10:00:00+00:00")
    (listed,) = (await door.call(VAT_FILINGS_LIST, {})).data["filings"]
    change = listed["changed_after_filing"]
    assert [voucher["journal_entry_id"] for voucher in change["verifikat"]] == [late]
    assert change["rutor_change"]["ruta49"] == 250

  @pytest.mark.parametrize("dry_run", [True, False])
  async def test_refusals(self, door: Door, dry_run: bool) -> None:
    early = await door.call(VAT_FILINGS_MARK, {**FILED, "filed_on": "2026-03-31"}, dry_run=dry_run)
    assert (early.ok, early.code) == (False, "VAT_FILING_DATE_BEFORE_PERIOD_END")
    assert (await door.call(VAT_FILINGS_UNMARK, Q1, dry_run=dry_run)).code == "VAT_FILING_NOT_FOUND"

  async def test_the_preview_offers_the_lock_while_the_last_day_is_open(self, door: Door) -> None:
    preview = (await door.call(VAT_FILINGS_MARK, FILED, dry_run=True)).preview
    assert (preview["effect"], preview["current"]) == ("create", None)
    assert preview["lock_offer"] == {"through": "2026-03-31", "open_year_end": None}
    assert (await door.call(VAT_FILINGS_LIST, {})).data == {"filings": []}

    offer = await books_lock_offer(door.session, door.company_id, "2026-12-31", "filed")
    assert offer is not None
    assert (offer["tool"], offer["args"]) == ("gnubok_update_bookkeeping_lock", {"bookkeeping_locked_through": "2026-12-31"})
    assert "The declaration is filed: ask the user whether to lock the books through 2026-12-31" in offer["description"]
    assert "the räkenskapsår ending 2026-12-31 is not closed" in offer["description"]

    await lock_through(door, "2026-12-31")
    assert (await door.call(VAT_FILINGS_MARK, FILED, dry_run=True)).preview["lock_offer"] is None
    assert await books_lock_offer(door.session, door.company_id, "2026-12-31", "once_filed") is None


class TestVatSettlement:
  async def test_the_proposal_is_booked_as_reviewed(self, door: Door) -> None:
    proposal = (await door.call(REPORTS_VAT_SETTLEMENT_PROPOSAL, Q1)).data
    assert (proposal["filed_net"], proposal["booking_status"], proposal["existing_entries"]) == (1500, "none", [])

    dry = await door.call(VAT_BOOK_SETTLEMENT, Q1, dry_run=True)
    assert (dry.dry_run, await entries(door)) == (True, 1)
    assert VAT_BOOK_SETTLEMENT.mcp is not None
    assert VAT_BOOK_SETTLEMENT.mcp.stage is not None
    assert VAT_BOOK_SETTLEMENT.mcp.stage.pin_params is not None
    pinned = VAT_BOOK_SETTLEMENT.mcp.stage.pin_params(Q1, dry.preview)
    assert pinned == {**Q1, "expected_fingerprint": proposal["fingerprint"]}

    booked = await door.call(VAT_BOOK_SETTLEMENT, pinned)
    assert (booked.ok, booked.created, booked.data["entry_date"], await entries(door)) == (True, True, "2026-03-31", 2)
    after = (await door.call(REPORTS_VAT_SETTLEMENT_PROPOSAL, Q1)).data
    (listed,) = after["existing_entries"]
    # Qualified on the machine doors: the dashboard's proposal names the verifikat `id`.
    assert listed["journal_entry_id"] == booked.data["journal_entry_id"]
    assert "id" not in listed
    assert (await door.call(VAT_BOOK_SETTLEMENT, pinned)).code == "VAT_SETTLEMENT_ALREADY_BOOKED"

  async def test_refuses_a_proposal_that_changed(self, door: Door) -> None:
    refused: Any = await door.call(VAT_BOOK_SETTLEMENT, {**Q1, "expected_fingerprint": "0" * 64})
    assert (refused.code, await entries(door)) == ("VAT_SETTLEMENT_PROPOSAL_CHANGED", 1)
    assert (await door.call(VAT_BOOK_SETTLEMENT, {**Q1, "period": 2})).code == "VAT_SETTLEMENT_EMPTY"
