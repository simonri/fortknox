"""Ports of the GET cases route.test.ts gained at f55bc8614 (bookkeeping.delta.04): hide_reversed, the account, amount
and date readings of the search (verifikat_search), include_counts, the Belopp sort through list_verifikat_by_amount,
the 1,000-row ceiling and the database failures answered through error_response(db_error(...)).

Accounted's tests asserted the PostgREST calls the route built (selects, or/eq filters, rpc arguments). Here every
case runs against real rows and asserts what those calls selected; where a case pins an RPC's arguments, the RPC's port
is spied and still runs. A database failure is a real driver error (raised by Postgres with the TS case's code) thrown
from the read the TS queued it on.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import engine, journal_list_endpoints, journal_queries, underlag_counts, verifikat_list_rpc
from api.bookkeeping.verifikat_search import read_verifikat_query_search, read_verifikat_search, verifikat_search_readings
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import Calls, entry, ledger, replace
from api.tests.bookkeeping.test_journal_list_routes import COST, URL, exempt, ids, invoice, spy_rpc
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_document, insert_user
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


@pytest_asyncio.fixture
async def s(session: AsyncSession, user: User, company: UUID) -> Seeded:
  return await ledger(session, user, company, "1630", "2640")


async def driver_error(session: AsyncSession, message: str, code: str) -> DBAPIError:
  """A real driver error: Postgres raising `message` with `code`, caught in a savepoint."""
  try:
    async with session.begin_nested():
      await session.execute(text(f"DO $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{code}'; END $$"))
  except DBAPIError as err:
    return err
  raise AssertionError("the statement did not fail")


def spy_by_amount(monkeypatch: pytest.MonkeyPatch) -> Calls:
  """Records list_verifikat_by_amount's calls and runs the real one."""
  calls = Calls()
  real = verifikat_list_rpc.list_verifikat_by_amount

  async def spy(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    return await real(*args, **kwargs)

  monkeypatch.setattr(verifikat_list_rpc, "list_verifikat_by_amount", spy)
  return calls


def period(s: Seeded, **params: str) -> dict[str, str]:
  return {"period_id": str(s.fiscal_period_id), **params}


# ── hide_reversed ────────────────────────────────────────────────────────────────────────────────────────────


class TestHideReversed:
  async def test_hides_every_storno_and_reversed_original_under_hide_reversed_pure_pairs_included(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    corrected = await entry(session, s, number=1)
    await engine.reverse_entry(session, s.company_id, s.user_id, str(corrected))
    correction = await entry(session, s, number=3, source_type="correction", correction_of_id=corrected)
    duplicate = await entry(session, s, number=4)
    await engine.reverse_entry(session, s.company_id, s.user_id, str(duplicate))
    kept = await entry(session, s, number=6)
    await entry(session, s, number=0, status="draft")
    # The list's default shape (year selected, date sort) plus the option.
    res = await client.get(URL, params=period(s, sort_by="date_desc", exclude_draft="true", hide_reversed="true"))
    assert res.status_code == 200
    # The include_related query has no such filter: the direct query serves it.
    assert rpc.args == []
    assert set(ids(res)) == {str(correction), str(kept)}
    assert res.json()["count"] == 2

  async def test_does_not_hide_a_pure_storno_pair_without_hide_reversed_so_the_default_series_stays_gapless(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    duplicate = await entry(session, s, number=1)
    storno = await engine.reverse_entry(session, s.company_id, s.user_id, str(duplicate))
    res = await client.get(URL, params=period(s, include_related="false", collapse_corrections="true"))
    assert set(ids(res)) == {str(duplicate), storno["id"]}


# ── search readings ──────────────────────────────────────────────────────────────────────────────────────────


def on(account: str, amount: int) -> tuple[Line, ...]:
  return (Line(account, debit_amount=amount), Line("1930", credit_amount=amount))


class TestAccountSearch:
  async def test_finds_verifikat_with_a_line_on_a_four_digit_account_next_to_the_text_match(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    on_account = await entry(session, s, number=1, description="Skatt", lines=on("1630", 500))
    mentions = await entry(session, s, number=2, description="Flytt till 1630", lines=COST)
    await entry(session, s, number=3, description="Annat", lines=COST)
    res = await client.get(URL, params=period(s, search=" 1630 "))
    assert res.status_code == 200
    assert rpc.args == []
    assert set(ids(res)) == {str(on_account), str(mentions)}
    # `lines` still carries every line of each verifikat, not only the matching one.
    lines = {e["id"]: e["lines"] for e in res.json()["data"]}
    assert len(lines[str(on_account)]) == 2

  async def test_counts_and_pages_the_widened_set_in_the_same_statement(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = [await entry(session, s, number=n, description="Skatt", lines=on("1630", 100 + n)) for n in range(1, 8)]
    res = await client.get(URL, params=period(s, search="1630", limit="2", offset="4", sort_by="voucher_asc"))
    assert ids(res) == [str(e[4]), str(e[5])]
    assert res.json()["count"] == 7

  async def test_keeps_the_other_list_filters_on_an_account_search(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    hit = await entry(session, s, number=1, series="B", entry_date="2026-03-01", lines=on("1630", 100))
    await entry(session, s, number=1, series="A", entry_date="2026-03-01", lines=on("1630", 100))
    await entry(session, s, number=2, series="B", entry_date="2026-01-15", lines=on("1630", 100))
    reversed_one = await entry(session, s, number=3, series="B", entry_date="2026-03-02", lines=on("1630", 100))
    await engine.reverse_entry(session, s.company_id, s.user_id, str(reversed_one))
    await entry(session, s, number=0, series="B", status="draft", lines=on("1630", 100))
    res = await client.get(URL, params=period(s, search="1630", series="B", exclude_draft="true", hide_reversed="true", date_from="2026-02-01"))
    assert ids(res) == [str(hit)]

  async def test_reads_only_exactly_four_digits_as_an_account_number(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await entry(session, s, number=1, description="Skatt", lines=on("1630", 77))
    for needle in ("163", "16300", "16 30", "1630a", "konto 1630"):
      assert read_verifikat_search(needle).account is None, needle
      res = await client.get(URL, params=period(s, search=needle))
      assert ids(res) == [], needle

  async def test_leaves_a_search_that_is_neither_a_label_an_account_an_amount_nor_a_date_as_it_was(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    for needle in ("1630a", "konto 1630", "hyra mars", "12 500 kronor", "2026-3-15"):
      assert verifikat_search_readings(read_verifikat_query_search(needle, period_id="p")) == ["text"], needle
    text_hit = await entry(session, s, number=1, description="Hyra mars", lines=COST)
    await entry(session, s, number=2, description="Hyra april", lines=on("1630", 12500))
    res = await client.get(URL, params=period(s, search="hyra mars"))
    assert ids(res) == [str(text_hit)]

  async def test_does_not_join_the_lines_a_second_time_when_there_is_no_search(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    e = await entry(session, s, number=1, lines=(Line("6110", debit_amount=60), Line("2640", debit_amount=15), Line("1930", credit_amount=75)))
    res = await client.get(URL, params={"include_related": "false"})
    assert ids(res) == [str(e)]
    assert len(res.json()["data"][0]["lines"]) == 3


class TestAmountSearch:
  async def test_finds_verifikat_with_a_line_of_that_debit_or_credit_amount_next_to_the_text_match(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    debit = await entry(session, s, number=1, description="Konsult", lines=on("6110", 12500))
    credit = await entry(session, s, number=2, description="Försäljning", lines=(Line("1930", debit_amount=12500), Line("3001", credit_amount=12500)))
    mentions = await entry(session, s, number=3, description="Delbetalning 12 500", lines=COST)
    await entry(session, s, number=4, description="Annat", lines=on("6110", 12501))
    res = await client.get(URL, params=period(s, search="12 500"))
    assert res.status_code == 200
    assert rpc.args == []
    assert set(ids(res)) == {str(debit), str(credit), str(mentions)}

  async def test_reads_the_amount_in_every_form_the_box_promises_to_the_ore(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    whole = await entry(session, s, number=1, description="Hel", lines=on("6110", 12500))
    half = await entry(
      session, s, number=2, description="Halv", lines=(Line("6110", debit_amount=Decimal("12500.50")), Line("1930", credit_amount=Decimal("12500.50")))
    )
    forms = [("12500", whole), ("12 500", whole), ("12 500,50", half), ("12500.5", half), ("12 500 kr", whole), ("-12500", whole)]
    for needle, expected in forms:
      res = await client.get(URL, params=period(s, search=needle))
      assert ids(res) == [str(expected)], needle

  async def test_does_not_search_for_zero_every_line_has_one_side_at_zero(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    assert read_verifikat_search("0,00").amount is None
    await entry(session, s, number=1, lines=COST)
    mentions = await entry(session, s, number=2, description="Saldo 0,00", lines=COST)
    res = await client.get(URL, params=period(s, search="0,00"))
    assert ids(res) == [str(mentions)]

  async def test_counts_and_pages_the_widened_set_in_one_statement_under_the_other_list_filters(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    e = [await entry(session, s, number=n, series="B", description=f"Rad {n}", lines=on("6110", 12500)) for n in range(1, 8)]
    await entry(session, s, number=1, series="A", lines=on("6110", 12500))
    await entry(session, s, number=8, series="B", entry_date="2026-01-15", lines=on("6110", 12500))
    await entry(session, s, number=0, series="B", status="draft", lines=on("6110", 12500))
    res = await client.get(
      URL,
      params=period(s, search="12 500 kr", series="B", exclude_draft="true", date_from="2026-02-01", limit="2", offset="4", sort_by="voucher_asc"),
    )
    assert ids(res) == [str(e[4]), str(e[5])]
    assert res.json()["count"] == 7


class TestAmountOnlyInsideAPeriod:
  async def test_sends_the_query_main_sends_for_a_number_typed_with_no_period(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    # What MarkOrderBookedDialog sends once a person types: no period, no dates.
    assert read_verifikat_query_search("10432", period_id=None).amount is None
    order = await entry(session, s, number=1, description="Order 10432", lines=COST)
    await entry(session, s, number=2, description="Annat", lines=on("6110", 10432))
    res = await client.get(URL, params={"status": "posted", "exclude_draft": "true", "limit": "50", "sort_by": "date_desc", "search": "10432"})
    assert res.status_code == 200
    assert ids(res) == [str(order)]

  async def test_keeps_the_account_arm_for_four_digits_typed_with_no_period_and_adds_no_amount_to_it(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession
  ) -> None:
    on_account = await entry(session, s, number=1, description="Skatt", lines=on("1630", 500))
    await entry(session, s, number=2, description="Annat", lines=on("6110", 1630))
    res = await client.get(URL, params={"status": "posted", "exclude_draft": "true", "sort_by": "date_desc", "search": "1630"})
    assert ids(res) == [str(on_account)]

  async def test_reads_the_amount_once_a_fiscal_period_bounds_the_same_request(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    order = await entry(session, s, number=1, description="Order 10432", lines=COST)
    amount = await entry(session, s, number=2, description="Annat", lines=on("6110", 10432))
    res = await client.get(URL, params=period(s, status="posted", exclude_draft="true", limit="50", sort_by="date_desc", search="10432"))
    assert set(ids(res)) == {str(order), str(amount)}

  async def test_does_not_take_a_date_range_for_a_bound_it_can_span_every_year(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await entry(session, s, number=1, description="Annat", lines=on("6110", 12500))
    mentions = await entry(session, s, number=2, description="Betalt 12 500 kr", lines=COST)
    outside = await entry(session, s, number=3, description="Betalt 12 500 kr", entry_date="2026-01-01", lines=COST)
    res = await client.get(URL, params={"exclude_draft": "true", "date_from": "2026-02-01", "date_to": "2026-12-31", "search": "12 500 kr"})
    # The range still narrows the list, as a filter of its own.
    assert ids(res) == [str(mentions)]
    assert str(outside) not in ids(res)

  async def test_keeps_reading_a_date_with_no_period(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    dated = await entry(session, s, number=1, entry_date="2026-03-15", lines=COST)
    await entry(session, s, number=2, entry_date="2026-03-16", lines=COST)
    res = await client.get(URL, params={"status": "posted", "exclude_draft": "true", "search": "2026-03-15"})
    assert ids(res) == [str(dated)]


class TestDateSearch:
  async def test_finds_the_verifikat_of_one_bokforingsdatum_next_to_the_text_match(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    dated = await entry(session, s, number=1, entry_date="2026-03-15", lines=COST)
    mentions = await entry(session, s, number=2, entry_date="2026-04-01", description="Avser 2026-03-15", lines=COST)
    await entry(session, s, number=3, entry_date="2026-03-16", lines=COST)
    res = await client.get(URL, params=period(s, search="2026-03-15"))
    assert res.status_code == 200
    assert rpc.args == []
    assert set(ids(res)) == {str(dated), str(mentions)}

  async def test_reads_a_month_as_its_first_to_its_last_day(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    assert read_verifikat_search("2026-02").dates == ("2026-02-01", "2026-02-28")
    first = await entry(session, s, number=1, entry_date="2026-02-01", lines=COST)
    last = await entry(session, s, number=2, entry_date="2026-02-28", lines=COST)
    await entry(session, s, number=3, entry_date="2026-03-01", lines=COST)
    await entry(session, s, number=4, entry_date="2026-01-31", lines=COST)
    res = await client.get(URL, params=period(s, search="2026-02"))
    assert set(ids(res)) == {str(first), str(last)}

  async def test_narrows_inside_the_date_range_of_the_filter_dialog_never_past_it(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    await entry(session, s, number=1, entry_date="2026-03-15", lines=COST)
    await entry(session, s, number=2, entry_date="2026-04-02", description="Avser 2026-03-15", lines=COST)
    res = await client.get(URL, params=period(s, search="2026-03-15", date_from="2026-03-20", date_to="2026-03-31"))
    assert ids(res) == []

  async def test_does_not_read_a_date_that_does_not_exist(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    assert read_verifikat_search("2026-02-31").dates is None
    await entry(session, s, number=1, entry_date="2026-03-03", lines=COST)
    mentions = await entry(session, s, number=2, description="Fel datum 2026-02-31", lines=COST)
    res = await client.get(URL, params=period(s, search="2026-02-31"))
    assert ids(res) == [str(mentions)]


# ── limits and failures ──────────────────────────────────────────────────────────────────────────────────────


class TestLimitsAndFailures:
  async def test_clamps_a_large_limit_to_the_1000_rows_one_request_can_return_and_floors_a_negative_offset(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seen: list[int] = []
    real = journal_queries.with_lines

    async def spy(session: AsyncSession, headers: Any) -> Any:
      seen.append(len(headers))
      return await real(session, headers)

    monkeypatch.setattr(journal_queries, "with_lines", spy)
    await session.execute(
      text("""
        INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
        SELECT :u, :c, :fp, 0, 'A', DATE '2026-06-01', 'Utkast', 'manual', 'draft' FROM generate_series(1, 1001)
      """),
      {"u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id},
    )
    res = await client.get(URL, params={"limit": "999999", "offset": "-5", "include_related": "false"})
    assert res.status_code == 200
    assert journal_list_endpoints.MAX_LIMIT == 1000
    assert seen == [1000]
    assert len(res.json()["data"]) == 1000
    assert res.json()["count"] == 1001

  async def test_passes_the_clamped_limit_to_the_fiscal_period_rpc_as_well(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc = spy_rpc(monkeypatch)
    res = await client.get(URL, params=period(s, limit="100000", offset="2000"))
    assert res.status_code == 200
    assert (rpc.kwargs[0]["limit"], rpc.kwargs[0]["offset"]) == (1000, 2000)

  async def test_returns_500_internal_error_on_database_error(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await entry(session, s, number=1, lines=COST)
    replace(monkeypatch, journal_queries, "with_lines", raises=await driver_error(session, "DB error", "XX000"))
    res = await client.get(URL)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    # Raw driver messages never reach the response field (issue #337).
    assert "DB error" not in res.json()["error"]["message"]

  async def test_answers_a_statement_timeout_as_a_retryable_503_transient_error_and_logs_the_database_message(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await entry(session, s, number=1, lines=COST)
    replace(monkeypatch, journal_queries, "with_lines", raises=await driver_error(session, "canceling statement due to statement timeout", "57014"))
    with capture_logs() as logs:
      res = await client.get(URL, params={"exclude_draft": "true", "sort_date": "desc"})
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "TRANSIENT_ERROR"
    assert "statement timeout" not in res.json()["error"]["message"]
    logged = [e for e in logs if e["event"] == "TRANSIENT_ERROR"]
    assert len(logged) == 1
    assert "Journal entries: canceling statement due to statement timeout" in str(logged[0]["error"])


# ── include_counts ───────────────────────────────────────────────────────────────────────────────────────────


class TestIncludeCounts:
  async def counted(self, session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
    """je-1 with two underlag, je-2 with a customer invoice pointing at it and an "Inget underlag krävs" mark."""
    one = await entry(session, s, number=1, lines=COST)
    two = await entry(session, s, number=2, lines=COST)
    await insert_document(session, s, one)
    await insert_document(session, s, one)
    await invoice(session, s, journal_entry_id=two)
    await exempt(session, s, two)
    await session.execute(text("UPDATE journal_entry_no_doc_required SET reason = 'Bankavgift' WHERE journal_entry_id = :e"), {"e": two})
    return one, two

  async def test_leaves_the_counts_out_unless_asked_and_reads_none(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await self.counted(session, s)
    calls = replace(monkeypatch, underlag_counts, "count_underlag_for_journal_entries")
    res = await client.get(URL)
    assert res.status_code == 200
    assert set(res.json()) == {"data", "count"}
    assert calls.args == []

  async def test_carries_the_counts_for_the_page_rows_on_the_direct_path(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    one, two = await self.counted(session, s)
    res = await client.get(URL, params={"include_counts": "true"})
    assert res.status_code == 200
    body = res.json()
    assert ids(res) == [str(one), str(two)]
    assert body["count"] == 2
    assert body["attachment_counts"] == {str(one): 2}
    assert body["invoice_references"] == {str(two): 1}
    # The rows' "Inget underlag krävs" marks ride along too.
    assert body["no_doc_required"] == {str(two): "Bankavgift"}

  async def test_carries_them_on_the_include_related_rpc_path_too(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rpc = spy_rpc(monkeypatch)
    one, _ = await self.counted(session, s)
    res = await client.get(URL, params=period(s, include_counts="true"))
    assert len(rpc.args) == 1
    assert res.json()["attachment_counts"] == {str(one): 2}

  async def test_carries_them_on_the_missing_underlag_path_in_the_page_order(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    e1 = await entry(session, s, number=1, lines=COST)
    e3 = await entry(session, s, number=3, lines=COST)
    real = underlag_counts.count_underlag_for_journal_entries
    asked: list[list[str]] = []

    async def spy(session: AsyncSession, company_id: Any, entry_ids: Any) -> Any:
      asked.append(list(entry_ids))
      return await real(session, company_id, entry_ids)

    monkeypatch.setattr(underlag_counts, "count_underlag_for_journal_entries", spy)
    res = await client.get(URL, params={"missing_underlag": "true", "exclude_draft": "true", "include_counts": "true", "sort_by": "voucher_desc"})
    assert asked == [[str(e3), str(e1)]]
    assert res.json()["attachment_counts"] == {}
    assert res.json()["invoice_references"] == {}

  async def test_reads_no_counts_for_an_empty_page(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = replace(monkeypatch, underlag_counts, "count_underlag_for_journal_entries")
    res = await client.get(URL, params={"include_counts": "true"})
    assert res.status_code == 200
    assert res.json()["data"] == []
    assert calls.args == []

  async def test_still_answers_the_rows_when_the_count_reads_fail_without_the_counts(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    one = await entry(session, s, number=1, lines=COST)
    replace(monkeypatch, underlag_counts, "count_underlag_for_journal_entries", raises=await driver_error(session, "statement timeout", "57014"))
    res = await client.get(URL, params={"include_counts": "true"})
    assert res.status_code == 200
    assert res.json() == {"data": res.json()["data"], "count": 1}
    assert ids(res) == [str(one)]


# ── sorted by Belopp ─────────────────────────────────────────────────────────────────────────────────────────


class TestSortedByBelopp:
  async def test_returns_401_when_not_authenticated_before_any_read(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", URL, params={"sort_by": "total_desc", "exclude_draft": "true"})
    assert res.status_code == 401

  async def test_answers_a_malformed_period_id_as_400_validation_error(self, client: httpx.AsyncClient, s: Seeded) -> None:
    res = await client.get(URL, params={"sort_by": "total_desc", "period_id": "inte-ett-id"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

  async def test_returns_the_page_the_rpc_sorted_in_its_order_with_the_full_total(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy_by_amount(monkeypatch)
    e = {n: await entry(session, s, number=n, lines=on("6110", amount)) for n, amount in ((1, 300), (2, 900), (3, 100), (4, 500), (5, 700))}
    res = await client.get(URL, params={"sort_by": "total_desc", "exclude_draft": "true", "collapse_corrections": "true", "limit": "3", "offset": "1"})
    assert res.status_code == 200
    # 900, 700, 500, 300, 100: the page from offset 1.
    assert ids(res) == [str(e[5]), str(e[4]), str(e[1])]
    assert res.json()["count"] == 5
    assert len(calls.args) == 1
    assert len(res.json()["data"][0]["lines"]) == 2

  async def test_orders_by_the_amount_the_belopp_column_shows_not_the_omslutning(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: a single money line shows its own amount (voucherDisplayAmount), so a 1 000 kr payment split over three
    cost lines sorts by 1 000 even with an omslutning that is the same, and a two-sided transfer between two money
    accounts (no single money line) sorts by its omslutning."""
    small = await entry(session, s, number=1, lines=on("6110", 200))
    split = await entry(
      session,
      s,
      number=2,
      lines=(Line("6110", debit_amount=400), Line("2640", debit_amount=100), Line("1630", debit_amount=500), Line("1930", credit_amount=1000)),
    )
    big = await entry(session, s, number=3, lines=on("6110", 1500))
    res = await client.get(URL, params={"sort_by": "total_asc", "include_related": "false"})
    assert ids(res) == [str(small), str(split), str(big)]

  async def test_sends_the_order_the_direct_query_built_for_every_sort_stack(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    stacks = [
      ("total_desc", ["display_amount.desc", "voucher_series.desc", "voucher_number.desc", "id.desc"]),
      ("total_asc", ["display_amount.asc", "voucher_series.asc", "voucher_number.asc", "id.asc"]),
      ("total_desc,description_asc", ["display_amount.desc", "description.asc", "voucher_series.asc", "voucher_number.asc", "id.asc"]),
      ("voucher_asc,total_desc", ["voucher_series.asc", "voucher_number.asc", "display_amount.desc", "id.desc"]),
      ("date_desc,total_asc", ["entry_date.desc", "display_amount.asc", "voucher_series.asc", "voucher_number.asc", "id.asc"]),
    ]
    for sort_by, order in stacks:
      calls = spy_by_amount(monkeypatch)
      res = await client.get(URL, params=period(s, sort_by=sort_by, exclude_draft="true"))
      assert res.status_code == 200
      assert (sort_by, calls.kwargs[0]["order"]) == (sort_by, order)

  async def test_passes_the_direct_query_s_filters_through_one_for_one(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy_by_amount(monkeypatch)
    rows = replace(monkeypatch, journal_queries, "entries_with_lines", returns=[])
    res = await client.get(
      URL,
      params=period(
        s,
        sort_by="total_asc",
        exclude_draft="true",
        date_from="2026-01-01",
        date_to="2026-06-30",
        series="B",
        collapse_corrections="true",
        # Four digits inside a fiscal year: text, account and amount.
        search="1930",
        limit="50",
        offset="100",
      ),
    )
    assert res.status_code == 200
    assert res.json() == {"data": [], "count": 0}
    assert calls.args[0][1] == s.company_id
    assert calls.kwargs[0] == {
      "period_id": str(s.fiscal_period_id),
      "status": None,
      "exclude_draft": True,
      "date_from": "2026-01-01",
      "date_to": "2026-06-30",
      "series": "B",
      "search_pattern": "%1930%",
      "search_voucher_series": None,
      "search_voucher_number": None,
      "search_account": "1930",
      "search_amount": Decimal(1930),
      "search_date_from": None,
      "search_date_to": None,
      "hide_reversed": False,
      "collapse_corrections": True,
      "order": ["display_amount.asc", "voucher_series.asc", "voucher_number.asc", "id.asc"],
      "limit": 50,
      "offset": 100,
    }
    # No page rows to read for an empty page.
    assert rows.args == []

  async def test_filters_the_belopp_page_like_the_direct_query(self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession) -> None:
    """Extra: the RPC's filters on real rows (series, dates, the search arms, cancelled and drafts left out)."""
    hit = await entry(session, s, number=1, series="B", entry_date="2026-02-01", lines=on("1630", 300))
    by_amount = await entry(session, s, number=2, series="B", entry_date="2026-02-02", lines=on("6110", 1930))
    await entry(session, s, number=3, series="B", entry_date="2026-02-03", lines=on("6110", 50))
    await entry(session, s, number=4, series="A", entry_date="2026-02-04", lines=on("1630", 50))
    await entry(session, s, number=5, series="B", entry_date="2026-07-01", lines=on("1630", 50))
    await entry(session, s, number=0, series="B", status="draft", lines=on("1630", 50))
    res = await client.get(URL, params=period(s, sort_by="total_desc", exclude_draft="true", series="B", date_to="2026-06-30", search="1630"))
    assert ids(res) == [str(hit)]
    res = await client.get(URL, params=period(s, sort_by="total_desc", exclude_draft="true", series="B", search="1930"))
    # Every verifikat has a 1930 line: the account arm finds them all, the largest first.
    assert ids(res)[:2] == [str(by_amount), str(hit)]

  async def test_reads_no_amount_without_a_fiscal_year_and_folds_nothing_it_already_hides(
    self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    calls = spy_by_amount(monkeypatch)
    await client.get(URL, params={"sort_by": "total_desc", "status": "posted", "hide_reversed": "true", "collapse_corrections": "true", "search": "a*b 50%"})
    got = calls.kwargs[0]
    assert got["period_id"] is None
    assert got["status"] == "posted"
    assert got["hide_reversed"] is True
    assert got["collapse_corrections"] is False
    # LIKE wildcards typed are literals; * is a wildcard, as PostgREST reads it.
    assert got["search_pattern"] == "%a%b 50\\%%"
    assert got["search_amount"] is None

  async def test_answers_a_statement_timeout_as_503_and_logs_the_query_shape_never_the_needle(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(
      monkeypatch, verifikat_list_rpc, "list_verifikat_by_amount", raises=await driver_error(session, "canceling statement due to statement timeout", "57014")
    )
    with capture_logs() as logs:
      res = await client.get(
        URL,
        params=period(s, sort_by="total_desc,description_asc", search="Hemlig hyra", exclude_draft="true", limit="20", offset="40"),
      )
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "TRANSIENT_ERROR"
    logged = [e for e in logs if e["event"] == "TRANSIENT_ERROR"]
    assert len(logged) == 1
    assert logged[0]["list_query"] == {"sort_by": "total_desc,description_asc", "period": True, "search": ["text"], "offset": 40, "limit": 20}
    assert "statement timeout" in str(logged[0]["error"])
    # Neither the bound context nor the error line itself carries the needle.
    assert "Hemlig" not in str(logs)

  async def test_names_each_reading_of_the_needle_in_the_shape(
    self, client: httpx.AsyncClient, s: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    replace(monkeypatch, verifikat_list_rpc, "list_verifikat_by_amount", raises=await driver_error(session, "timeout", "57014"))
    with capture_logs() as logs:
      await client.get(URL, params=period(s, sort_by="total_desc", search="1930"))
    shapes = [e["list_query"] for e in logs if "list_query" in e]
    assert shapes[0] == {"sort_by": "total_desc", "period": True, "search": ["text", "account", "amount"], "offset": 0, "limit": 50}

  async def test_answers_a_refusal_of_the_rpc_as_a_500_and_logs_it(self, client: httpx.AsyncClient, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, verifikat_list_rpc, "list_verifikat_by_amount", returns={"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_INVALID_ORDER"})
    rows = replace(monkeypatch, journal_queries, "entries_with_lines", returns=[])
    with capture_logs() as logs:
      res = await client.get(URL, params={"sort_by": "total_desc"})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert any("LIST_VERIFIKAT_BY_AMOUNT_INVALID_ORDER" in str(e.get("error")) for e in logs)
    assert rows.args == []


# ── the list RPC ports' own refusals ─────────────────────────────────────────────────────────────────────────


class TestListRpcRefusals:
  """Extra: list_verifikat_by_amount / list_verifikat_missing_underlag refuse a caller outside the company and an
  order token outside their allowlist, as the SQL did."""

  async def test_refuses_an_unknown_order_token_and_more_than_eight_terms(self, session: AsyncSession, s: Seeded) -> None:
    for fn, code in (
      (verifikat_list_rpc.list_verifikat_by_amount, "LIST_VERIFIKAT_BY_AMOUNT_INVALID_ORDER"),
      (verifikat_list_rpc.list_verifikat_missing_underlag, "LIST_VERIFIKAT_MISSING_UNDERLAG_INVALID_ORDER"),
    ):
      assert await fn(session, s.company_id, order=["amount.desc"]) == {"ok": False, "code": code}
      assert await fn(session, s.company_id, order=["id.asc"] * 9) == {"ok": False, "code": code}

  async def test_refuses_a_signed_in_caller_who_is_not_a_member(self, session: AsyncSession, s: Seeded) -> None:
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      assert await verifikat_list_rpc.list_verifikat_by_amount(session, s.company_id) == {"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_FORBIDDEN"}
      assert await verifikat_list_rpc.list_verifikat_missing_underlag(session, s.company_id) == {
        "ok": False,
        "code": "LIST_VERIFIKAT_MISSING_UNDERLAG_FORBIDDEN",
      }
    async with as_user(session, s.user_id):
      assert (await verifikat_list_rpc.list_verifikat_by_amount(session, s.company_id))["ok"] is True

  async def test_clamps_the_limit_to_the_1000_row_ceiling(self, session: AsyncSession, s: Seeded) -> None:
    for n in (1, 2, 3):
      await entry(session, s, number=n, lines=COST)
    page = await verifikat_list_rpc.list_verifikat_missing_underlag(session, s.company_id, limit=0)
    assert (page["total_count"], len(page["ids"])) == (3, 1)
