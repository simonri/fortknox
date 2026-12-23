"""Ports of POST /bookkeeping/journal-entries' tests added or changed at f55bc8614 (bookkeeping.delta.04):

- journal-entries/__tests__/route.voucher-warnings.test.ts (6): booking-time voucher warnings. check_voucher_plausibility
  is bookkeeping.api.16's (a stub answering none): the cases fake its answer for these lines, INPUT_VAT_ABOVE_RATE, as
  the TS computed it.
- journal-entries/__tests__/route.vat-settlement.test.ts (10): a reviewed momsredovisning. The gate and the race
  answer are reports.api.09's (lib/reports/vat-settlement-booking.ts, a PortStub): the cases that reach them are
  needs_stub on it; the 401, the 400 schema refusal and the two cases that never reach the gate run.
- route.test.ts's new POST case (a verifikat in a locked year answers 400 PERIOD_LOCKED) and its new missing_underlag
  cases (one RPC call and one page read; the scope, page and sort passed through).
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_queries, missing_underlag, voucher_plausibility
from api.bookkeeping.service import BookkeepingDatabaseError
from api.models.user import User
from api.reports import vat_settlement_booking
from api.tests.bookkeeping.conftest import anonymous
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import Calls, entry, ledger, replace
from api.tests.bookkeeping.test_journal_list_routes import COST, URL, body, ids
from api.tests.fixtures.pg import Seeded
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GATE = "api.reports.vat_settlement_booking.gate_reviewed_vat_settlement"
RACE_LOST = "api.reports.vat_settlement_booking.reviewed_vat_settlement_race_lost"


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company, "2611", "2641", "2650", "5460")


def spy(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> Calls:
  """Records the calls of `module.name` and runs the real one."""
  calls = Calls()
  real = getattr(module, name)

  async def recording(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    return await real(*args, **kwargs)

  monkeypatch.setattr(module, name, recording)
  return calls


# ── route.voucher-warnings.test.ts ───────────────────────────────────────────────────────────────────────────

INPUT_VAT_ABOVE_RATE = {"code": "INPUT_VAT_ABOVE_RATE", "message_sv": "Ingående moms överstiger 25 %.", "message_en": "Input VAT exceeds 25 %.", "details": {}}


def discount_as_vat(s: Seeded, **overrides: Any) -> dict[str, Any]:
  """A receipt whose discount total was typed as VAT (2026-10-26 sweep)."""
  return {
    **body(
      s,
      entry_date="2026-07-05",
      description="Dryck till kontoret",
      lines=[
        {"account_number": "5460", "debit_amount": 195.7, "credit_amount": 0},
        {"account_number": "2641", "debit_amount": 135.3, "credit_amount": 0},
        {"account_number": "1930", "debit_amount": 0, "credit_amount": 331},
      ],
    ),
    **overrides,
  }


async def acknowledgements(session: AsyncSession, s: Seeded) -> list[Any]:
  return list(
    (await session.execute(text("SELECT event_type, aggregate_id::text, payload FROM processing_history WHERE company_id = :c"), {"c": s.company_id})).all()
  )


class TestVoucherWarnings:
  @pytest.fixture(autouse=True)
  def _plausibility(self, monkeypatch: pytest.MonkeyPatch) -> None:
    def check(lines: Any) -> list[dict[str, Any]]:
      over = any(ln["account_number"] == "2641" and float(ln.get("debit_amount") or 0) > 100 for ln in lines)
      return [dict(INPUT_VAT_ABOVE_RATE)] if over else []

    monkeypatch.setattr(voucher_plausibility, "check_voucher_plausibility", check)

  async def test_asks_before_the_same_verifikat_is_posted_twice(self, client: httpx.AsyncClient, s: Seeded) -> None:
    """Fortknox: the duplicate check on the lines the route parsed (the TS cases mock it)."""
    typed = discount_as_vat(s, acknowledged_warnings=["INPUT_VAT_ABOVE_RATE"])
    first = await client.post(URL, json=typed)
    assert first.status_code == 200
    again = await client.post(URL, json=typed)
    assert again.status_code == 409
    [_, twin] = again.json()["error"]["details"]["warnings"]
    assert (twin["code"], twin["details"]["journal_entry_id"]) == ("POSSIBLE_DUPLICATE_VOUCHER", first.json()["data"]["id"])
    confirmed = await client.post(URL, json={**typed, "acknowledged_warnings": ["INPUT_VAT_ABOVE_RATE", "POSSIBLE_DUPLICATE_VOUCHER"]})
    assert confirmed.status_code == 200

  async def test_refuses_with_voucher_needs_confirmation_and_the_warnings_before_anything_is_posted(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=discount_as_vat(s))
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert [w["code"] for w in error["details"]["warnings"]] == ["INPUT_VAT_ABOVE_RATE"]
    assert calls.args == []

  async def test_posts_once_the_person_confirmed_the_warnings_and_records_that_they_did(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=discount_as_vat(s, acknowledged_warnings=["INPUT_VAT_ABOVE_RATE"]))
    assert res.status_code == 200
    assert len(calls.args) == 1
    # The engine never sees the acknowledgement.
    assert "acknowledged_warnings" not in calls.args[0][3]
    recorded = await acknowledgements(session, s)
    assert len(recorded) == 1
    assert recorded[0][0] == "VoucherWarningsAcknowledged"
    assert recorded[0][1] == res.json()["data"]["id"]
    assert recorded[0][2]["codes"] == ["INPUT_VAT_ABOVE_RATE"]
    assert recorded[0][2]["door"] == "dashboard_voucher"

  async def test_refuses_a_confirmation_that_does_not_cover_every_warning(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=discount_as_vat(s, acknowledged_warnings=["REVERSE_CHARGE_ONE_SIDED"]))
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert calls.args == []

  async def test_rejects_an_unknown_warning_code_with_400(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.post(URL, json=discount_as_vat(s, acknowledged_warnings=["ANYTHING"]))
    assert res.status_code == 400

  async def test_saves_a_draft_without_asking_the_commit_asks(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = spy(monkeypatch, engine, "create_draft_entry")
    res = await client.post(f"{URL}?as_draft=true", json=discount_as_vat(s))
    assert res.status_code == 200
    assert len(calls.args) == 1

  async def test_posts_an_ordinary_purchase_without_a_question(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    lines = [
      {"account_number": "5460", "debit_amount": 264.8, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 66.2, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 331},
    ]
    res = await client.post(URL, json=discount_as_vat(s, lines=lines))
    assert res.status_code == 200
    assert await acknowledgements(session, s) == []


# ── route.vat-settlement.test.ts ─────────────────────────────────────────────────────────────────────────────


def reviewed(s: Seeded, **overrides: Any) -> dict[str, Any]:
  """The reviewed proposal's lines as the dialog sends them, period attached."""
  return {
    **body(
      s,
      entry_date="2026-09-30",
      description="Momsredovisning Kvartal 3 2026",
      source_type="vat_settlement",
      lines=[
        {"account_number": "2611", "debit_amount": 2500, "credit_amount": 0},
        {"account_number": "2650", "debit_amount": 0, "credit_amount": 2500},
      ],
      vat_settlement_period={"period_type": "quarterly", "year": 2026, "period": 3},
    ),
    **overrides,
  }


async def vat_settlement(session: AsyncSession, s: Seeded, *, number: int, source_id: str | None = None) -> UUID:
  """A posted momsredovisning of 2026 Q3."""
  return await entry(session, s, number=number, entry_date="2026-09-30", source_type="vat_settlement", source_id=source_id, lines=COST)  # type: ignore[arg-type]


class TestReviewedVatSettlement:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = replace(monkeypatch, vat_settlement_booking, "gate_reviewed_vat_settlement")
    res = await anonymous(app, "POST", URL, json=reviewed(s))
    assert res.status_code == 401
    assert gate.args == []

  async def test_400_for_a_period_that_does_not_exist_quarter_5_before_anything_is_read(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    gate = replace(monkeypatch, vat_settlement_booking, "gate_reviewed_vat_settlement")
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=reviewed(s, vat_settlement_period={"period_type": "quarterly", "year": 2026, "period": 5}))
    assert res.status_code == 400
    assert gate.args == []
    assert calls.args == []

  @pytest.mark.needs_stub(GATE)
  async def test_books_the_reviewed_lines_keyed_on_the_period_and_the_engine_never_sees_the_period_field(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=reviewed(s))
    assert res.status_code == 200
    assert len(calls.args) == 1
    sent = calls.args[0][3]
    assert sent["source_type"] == "vat_settlement"
    assert sent["source_id"] == vat_settlement_booking.vat_settlement_source_id(str(s.company_id), {"start": "2026-07-01", "end": "2026-09-30"})
    assert sent["lines"] == reviewed(s)["lines"]
    assert "vat_settlement_period" not in sent

  @pytest.mark.needs_stub(GATE)
  async def test_409_vat_settlement_already_booked_naming_the_posted_settlement_writing_nothing(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await vat_settlement(session, s, number=4)
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=reviewed(s))
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "VAT_SETTLEMENT_ALREADY_BOOKED"
    assert res.json()["error"]["details"]["journal_entry_id"] == str(old)
    assert calls.args == []

  @pytest.mark.needs_stub(GATE)
  async def test_refuses_a_draft_of_an_already_settled_period_too(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await vat_settlement(session, s, number=4)
    calls = spy(monkeypatch, engine, "create_draft_entry")
    res = await client.post(f"{URL}?as_draft=true", json=reviewed(s))
    assert res.status_code == 409
    assert calls.args == []

  @pytest.mark.needs_stub(RACE_LOST)
  async def test_409_naming_the_winner_when_a_concurrent_booking_of_the_period_took_the_key_first(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    key = vat_settlement_booking.vat_settlement_source_id(str(s.company_id), {"start": "2026-07-01", "end": "2026-09-30"})
    real_gate = vat_settlement_booking.gate_reviewed_vat_settlement

    async def gate_then_lose(*args: Any, **kwargs: Any) -> Any:
      # The read above passed for both bookings; the other one gets there first.
      out = await real_gate(*args, **kwargs)
      await vat_settlement(session, s, number=7, source_id=key)
      return out

    monkeypatch.setattr(vat_settlement_booking, "gate_reviewed_vat_settlement", gate_then_lose)
    res = await client.post(URL, json=reviewed(s))
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "VAT_SETTLEMENT_ALREADY_BOOKED"
    assert res.json()["error"]["details"]["voucher_number"] == 7

  @pytest.mark.needs_stub(GATE)
  async def test_passes_a_helarsmoms_period_s_rakenskapsar_to_the_proposal(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = spy(monkeypatch, engine, "create_journal_entry")
    period = {"period_type": "yearly", "year": 2026, "period": 1, "fiscal_period_id": str(s.fiscal_period_id)}
    res = await client.post(URL, json=reviewed(s, vat_settlement_period=period))
    assert res.status_code == 200
    assert calls.args[0][3]["source_id"] == vat_settlement_booking.vat_settlement_source_id(str(s.company_id), {"start": "2026-01-01", "end": "2026-12-31"})

  @pytest.mark.needs_stub(GATE)
  async def test_404_fiscal_period_not_found_for_a_rakenskapsar_that_is_not_the_company_s_writing_nothing(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy(monkeypatch, engine, "create_journal_entry")
    period = {"period_type": "yearly", "year": 2026, "period": 1, "fiscal_period_id": "11111111-1111-4111-8111-111111111111"}
    res = await client.post(URL, json=reviewed(s, vat_settlement_period=period))
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "FISCAL_PERIOD_NOT_FOUND"
    assert calls.args == []

  async def test_a_vat_template_in_the_plain_form_no_period_books_as_before_unkeyed(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    gate = replace(monkeypatch, vat_settlement_booking, "gate_reviewed_vat_settlement")
    calls = spy(monkeypatch, engine, "create_journal_entry")
    template = reviewed(s)
    del template["vat_settlement_period"]
    res = await client.post(URL, json=template)
    assert res.status_code == 200
    assert gate.args == []
    assert "source_id" not in calls.args[0][3]

  async def test_ignores_a_period_sent_with_a_manual_voucher(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = replace(monkeypatch, vat_settlement_booking, "gate_reviewed_vat_settlement")
    calls = spy(monkeypatch, engine, "create_journal_entry")
    res = await client.post(URL, json=reviewed(s, source_type="manual"))
    assert res.status_code == 200
    assert gate.args == []
    assert "source_id" not in calls.args[0][3]


# ── route.test.ts: the new POST and missing_underlag cases ───────────────────────────────────────────────────


class TestCreateInALockedYear:
  async def test_answers_a_verifikat_dated_in_a_locked_year_as_400_period_locked_not_a_500_database_failure(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Production 2026-11-22: the period-lock trigger refused the draft insert (P0001).
    replace(
      monkeypatch,
      engine,
      "create_journal_entry",
      raises=BookkeepingDatabaseError(
        "create_draft_entry",
        'Cannot write to locked/closed fiscal period "Räkenskapsår 2025" (is_closed=t, locked_at=2026-11-22 11:03:58.82+00)',
        "P0001",
      ),
    )
    res = await client.post(URL, json=body(s, entry_date="2025-11-30", description="Bokat efter låsningen"))
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "PERIOD_LOCKED"


class TestMissingUnderlagPage:
  async def test_costs_one_rpc_call_and_one_page_row_read_however_long_the_ledger(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    for n in range(1, 31):
      await entry(session, s, number=n, lines=COST)
    rpc = spy(monkeypatch, missing_underlag, "list_verifikat_missing_underlag")
    reads = spy(monkeypatch, journal_queries, "entries_with_lines")
    res = await client.get(URL, params={"missing_underlag": "true", "exclude_draft": "true", "limit": "20"})
    assert res.status_code == 200
    assert res.json()["count"] == 30
    assert len(ids(res)) == 20
    assert len(rpc.args) == 1
    assert len(reads.args) == 1

  async def test_passes_the_scope_page_and_the_list_sort_through_to_the_rpc(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy(monkeypatch, missing_underlag, "list_verifikat_missing_underlag")
    reads = spy(monkeypatch, journal_queries, "entries_with_lines")
    params = {
      "missing_underlag": "true",
      "period_id": str(s.fiscal_period_id),
      "series": "B",
      "date_from": "2026-01-01",
      "date_to": "2026-06-30",
      "exclude_draft": "true",
      "sort_by": "total_desc",
      "limit": "50",
      "offset": "100",
    }
    res = await client.get(URL, params=params)
    assert res.status_code == 200
    assert res.json() == {"data": [], "count": 0}
    got = rpc.kwargs[0]
    assert rpc.args[0][1] == s.company_id
    assert (got["period_id"], got["series"], got["date_from"], got["date_to"]) == (str(s.fiscal_period_id), "B", "2026-01-01", "2026-06-30")
    # Amount sorts order by the amount the list shows (crm#1280).
    assert got["order"] == ["display_amount.desc", "voucher_series.desc", "voucher_number.desc", "id.desc"]
    assert (got["limit"], got["offset"]) == (50, 100)
    # No page rows to read for an empty page.
    assert reads.args == []

  async def test_sorts_the_missing_set_by_the_amount_the_list_shows(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: the display_amount order on real rows."""
    from api.tests.fixtures.pg import Line

    e = {n: await entry(session, s, number=n, lines=(Line("6110", debit_amount=a), Line("1930", credit_amount=a))) for n, a in ((1, 50), (2, 900), (3, 300))}
    res = await client.get(URL, params={"missing_underlag": "true", "exclude_draft": "true", "sort_by": "total_desc"})
    assert ids(res) == [str(e[2]), str(e[3]), str(e[1])]
