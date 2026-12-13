"""Ports of the src/lib/bookkeeping/__tests__ files filed under bookkeeping.api.02 whose subjects are ported in full:

- line-side.test.ts (15) against api.bookkeeping.line_side (bookkeeping.api.01's port); the 9 cases the f55bc8614 pin
  added (roundOre's exact öre halves, buildStornoLines, amountInCurrencyToStore) are behind the pin until
  bookkeeping.delta.21 brings line-side.ts to head
- cash-account-voucher-series.test.ts (7)
- no-doc-required.test.ts (5): markEntriesNoDocRequired
- update-draft-entry.test.ts (3): engine.updateDraftEntry
- missing-underlag.test.ts (4; 2 here): the two cases on the PostgREST URL shape (the candidate chunk sent once per
  URL as two .in() lookups, and 150-id chunks per lookup) are dropped: they pin how the ids travel in a GET query
  string, which a SQL array parameter does not have (DECISIONS 2026-11-16 bookkeeping.api.02).
"""

import importlib
import math
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine, missing_underlag, no_doc_required
from api.bookkeeping.cash_account_voucher_series import cash_account_series_override, resolve_cash_account_voucher_series
from api.bookkeeping.line_side import credit_natural, debit_natural
from api.bookkeeping.missing_underlag import MissingUnderlagFilters, MissingUnderlagQueryError, list_all_missing_underlag_ids, list_missing_underlag_page
from api.bookkeeping.service import CannotEditNonDraftError, JournalEntryNotBalancedError, JournalEntryNotFoundError
from api.money import js_round2
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import replace
from api.tests.fixtures.pg import Line, Seeded, insert_cash_account, insert_document, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal

LINE_SIDE_HEAD = behind_pin("files", "src/lib/bookkeeping/line-side.ts", "roundOre, buildStornoLines and amountInCurrencyToStore (bookkeeping.delta.21)")


def build_storno_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return importlib.import_module("api.bookkeeping.line_side").build_storno_lines(lines)


def amount_in_currency_to_store(currency: Any, amount: Any) -> Any:
  return importlib.import_module("api.bookkeeping.line_side").amount_in_currency_to_store(currency, amount)


def is_positive_zero(x: Any) -> bool:
  return x == 0 and math.copysign(1, x) > 0


# ── line-side ────────────────────────────────────────────────────────────────────────────────────────────────


class TestLineSide:
  async def test_debit_natural_books_a_positive_amount_as_debit(self) -> None:
    assert debit_natural(16000) == {"debit_amount": D(16000), "credit_amount": 0}

  async def test_debit_natural_flips_a_negative_amount_to_the_credit_side(self) -> None:
    assert debit_natural(-0.25) == {"debit_amount": 0, "credit_amount": D("0.25")}

  async def test_credit_natural_books_a_positive_amount_as_credit(self) -> None:
    assert credit_natural(1000) == {"debit_amount": 0, "credit_amount": D(1000)}

  async def test_credit_natural_flips_a_negative_amount_to_the_debit_side(self) -> None:
    assert credit_natural(-0.5) == {"debit_amount": D("0.5"), "credit_amount": 0}

  @LINE_SIDE_HEAD
  async def test_rounds_exact_ore_halves_up_where_naive_math_round_rounds_them_down(self) -> None:
    assert debit_natural(1.005) == {"debit_amount": D("1.01"), "credit_amount": 0}
    assert credit_natural(2.675) == {"debit_amount": 0, "credit_amount": D("2.68")}


class TestStornoLineValues:
  """correctEntry's storno lines (engine.storno_line_values): the foreign-currency amount is negated as the Decimal the
  numeric column returned, never through a float (PLAN 4.3), as engine.reverse_entry does."""

  @pytest.fixture(autouse=True)
  def _owners(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_engine_owner_stubs(monkeypatch)

  async def test_negates_amount_in_currency_as_a_decimal(self) -> None:
    line = {"account_number": "1510", "debit_amount": D("1234.56"), "credit_amount": D(0), "currency": "EUR"}
    [out] = engine.storno_line_values([{**line, "amount_in_currency": D("107.33"), "exchange_rate": D("11.5025")}])
    assert out["amount_in_currency"] == D("-107.33") and isinstance(out["amount_in_currency"], D)
    assert (out["debit_amount"], out["credit_amount"], out["currency"]) == (0, D("1234.56"), "EUR")

  async def test_negates_the_double_a_pg_row_carries_as_a_decimal(self) -> None:
    # engine.entry_with_lines hands the lines over as PostgREST JSON (pg_row), so a numeric arrives as a float.
    [out] = engine.storno_line_values([{"account_number": "1510", "debit_amount": 0, "credit_amount": 0, "amount_in_currency": 107.33}])
    assert out["amount_in_currency"] == D("-107.33") and isinstance(out["amount_in_currency"], D)

  async def test_keeps_a_missing_amount_in_currency_as_none(self) -> None:
    [out] = engine.storno_line_values([{"account_number": "1930", "debit_amount": D(0), "credit_amount": D(500), "amount_in_currency": None}])
    assert out["amount_in_currency"] is None

  async def test_rounds_to_ore_on_both_sides_and_keeps_zero_as_0_0(self) -> None:
    assert debit_natural(10.005) == {"debit_amount": D("10.01"), "credit_amount": 0}
    assert credit_natural(-10.004) == {"debit_amount": D(10), "credit_amount": 0}
    assert debit_natural(0) == {"debit_amount": 0, "credit_amount": 0}

  async def test_never_returns_a_negative_side(self) -> None:
    for n in (-1234.56, -0.01, 0, 0.01, 1234.56):
      for fn, sign in ((debit_natural, 1), (credit_natural, -1)):
        r = fn(n)
        assert r["debit_amount"] >= 0
        assert r["credit_amount"] >= 0
        assert js_round2(r["debit_amount"] - r["credit_amount"]) == sign * js_round2(n)


@LINE_SIDE_HEAD
class TestBuildStornoLines:
  async def test_swaps_the_sides_of_well_formed_lines_like_the_plain_swap(self) -> None:
    # Parity: for every well-formed line (one positive side) the storno equals the plain swap correctEntry used to write.
    lines: list[dict[str, Any]] = [
      {"debit_amount": 1000, "credit_amount": 0, "amount_in_currency": 90.5},
      {"debit_amount": 0, "credit_amount": 1000, "amount_in_currency": None},
      {"debit_amount": 0.01, "credit_amount": 0},
      {"debit_amount": 0, "credit_amount": 12345.67},
    ]
    for storno in build_storno_lines(lines):
      assert {"debit": storno["debit_amount"], "credit": storno["credit_amount"]} == {
        "debit": js_round2(storno["line"]["credit_amount"] or 0),
        "credit": js_round2(storno["line"]["debit_amount"] or 0),
      }
    assert [s["amount_in_currency"] for s in build_storno_lines(lines)] == [D("-90.5"), None, None, None]

  async def test_reverses_a_legacy_negative_side_line_to_a_positive_line_on_the_opposite_side(self) -> None:
    # A line booked before the non-negative CHECK: debit -0.25 is a credit of 0.25 in effect. The plain swap wrote
    # credit -0.25, which the CHECK refuses, so the rättelse of such a verifikat failed while storno succeeded.
    [storno] = build_storno_lines([{"debit_amount": -0.25, "credit_amount": 0}])
    assert (storno["debit_amount"], storno["credit_amount"]) == (D("0.25"), 0)
    [other] = build_storno_lines([{"debit_amount": 0, "credit_amount": -12.5}])
    assert (other["debit_amount"], other["credit_amount"]) == (0, D("12.5"))

  async def test_reads_numeric_strings_and_nulls(self) -> None:
    [storno] = build_storno_lines([{"debit_amount": "100.10", "credit_amount": None}])
    assert (storno["debit_amount"], storno["credit_amount"]) == (0, D("100.1"))


@LINE_SIDE_HEAD
class TestAmountInCurrencyToStore:
  """#3517: a revaluation leg on a USD cash account moves kronor and no dollars: it must stay readable as 0 USD, or the
  account's reconciliation reports gl_lines_missing_currency_amount for the whole period."""

  async def test_keeps_0_on_a_line_labelled_with_a_foreign_currency(self) -> None:
    assert amount_in_currency_to_store("USD", 0) == 0
    assert amount_in_currency_to_store("EUR", "0") == 0
    assert amount_in_currency_to_store("usd", 0) == 0
    assert is_positive_zero(amount_in_currency_to_store("USD", -0.0))

  async def test_keeps_null_for_0_on_a_sek_or_unlabelled_line_as_before(self) -> None:
    assert amount_in_currency_to_store("SEK", 0) is None
    assert amount_in_currency_to_store(" sek ", 0) is None
    assert amount_in_currency_to_store(None, 0) is None
    assert amount_in_currency_to_store("", 0) is None

  async def test_keeps_null_for_missing_empty_and_non_numeric_input(self) -> None:
    for currency in ("USD", "SEK", None):
      assert amount_in_currency_to_store(currency, None) is None
      assert amount_in_currency_to_store(currency, "") is None
      assert amount_in_currency_to_store(currency, "abc") is None
      assert amount_in_currency_to_store(currency, float("nan")) is None

  async def test_passes_every_non_zero_amount_through_unchanged_whatever_the_label(self) -> None:
    assert amount_in_currency_to_store("USD", 1150.5) == D("1150.5")
    assert amount_in_currency_to_store("USD", "-12.25") == D("-12.25")
    assert amount_in_currency_to_store("SEK", 100) == 100
    assert amount_in_currency_to_store(None, 90.5) == D("90.5")


@LINE_SIDE_HEAD
class TestBuildStornoLinesAmountInCurrency:
  async def test_mirrors_a_kept_0_as_0_not_minus_0_not_null_and_negates_the_rest(self) -> None:
    stornos = build_storno_lines(
      [
        {"debit_amount": 812.4, "credit_amount": 0, "currency": "USD", "amount_in_currency": 0},
        {"debit_amount": 0, "credit_amount": 812.4, "currency": "SEK", "amount_in_currency": 0},
        {"debit_amount": 1000, "credit_amount": 0, "currency": "EUR", "amount_in_currency": "90.50"},
        {"debit_amount": 0, "credit_amount": 1000, "currency": "EUR", "amount_in_currency": None},
      ]
    )
    amounts = [s["amount_in_currency"] for s in stornos]
    assert amounts == [0, None, D("-90.5"), None]
    assert is_positive_zero(amounts[0])


# ── cash-account-voucher-series ──────────────────────────────────────────────────────────────────────────────


class TestCashAccountVoucherSeries:
  async def test_returns_the_letter_when_the_account_carries_a_valid_override(self) -> None:
    assert cash_account_series_override({"voucher_series": "M"}) == "M"

  async def test_returns_none_for_null_missing_lowercase_or_multi_letter_values(self) -> None:
    for account in (None, {"voucher_series": None}, {}, {"voucher_series": "m"}, {"voucher_series": "AB"}, {"voucher_series": ""}):
      assert cash_account_series_override(account) is None

  async def test_skips_the_lookup_entirely_when_the_transaction_has_no_cash_account(self) -> None:
    class NoSession:
      def __getattr__(self, name: str) -> Any:
        raise AssertionError("no lookup expected")

    assert await resolve_cash_account_voucher_series(NoSession(), uuid4(), None) is None  # type: ignore[arg-type]

  async def test_returns_the_account_override_scoped_to_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    account = await insert_cash_account(session, s.company_id, "1930")
    await session.execute(text("UPDATE cash_accounts SET voucher_series = 'M' WHERE id = :id"), {"id": account})
    assert await resolve_cash_account_voucher_series(session, s.company_id, str(account)) == "M"
    other = await seed_company(session)
    assert await resolve_cash_account_voucher_series(session, other.company_id, str(account)) is None

  async def test_returns_none_when_the_account_has_no_override(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    account = await insert_cash_account(session, s.company_id, "1930")
    assert await resolve_cash_account_voucher_series(session, s.company_id, str(account)) is None

  async def test_returns_none_when_the_account_is_unknown(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await resolve_cash_account_voucher_series(session, s.company_id, str(uuid4())) is None

  async def test_fails_open_on_a_query_error(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # An id Postgres cannot read is the query error here; the booking still goes through.
    assert await resolve_cash_account_voucher_series(session, s.company_id, "ca-1") is None


# ── no-doc-required: markEntriesNoDocRequired ────────────────────────────────────────────────────────────────


class RecordingSession:
  """The session calls markEntriesNoDocRequired makes, recorded (the TS mocked supabase.from().upsert())."""

  def __init__(self, fail: bool = False) -> None:
    self.calls: list[dict[str, Any]] = []
    self.fail = fail

  @asynccontextmanager
  async def begin_nested(self) -> Any:
    yield

  async def execute(self, statement: Any, params: dict[str, Any]) -> None:
    if self.fail:
      raise DBAPIError("INSERT", params, Exception("insert failed"))
    self.calls.append(params)


class TestMarkEntriesNoDocRequired:
  async def test_writes_nothing_and_returns_0_for_an_empty_list(self) -> None:
    rec = RecordingSession()
    assert await no_doc_required.mark_entries_no_doc_required(rec, "c1", "u1", [], None) == 0  # type: ignore[arg-type]
    assert rec.calls == []

  async def test_inserts_one_chunk_with_the_right_rows_reason_and_conflict_options(self) -> None:
    rec = RecordingSession()
    assert await no_doc_required.mark_entries_no_doc_required(rec, "c1", "u1", ["a", "b"], "Importerad") == 2  # type: ignore[arg-type]
    assert rec.calls == [{"ids": ["a", "b"], "c": "c1", "u": "u1", "r": "Importerad"}]
    # ignoreDuplicates: ON CONFLICT (journal_entry_id) DO NOTHING.
    assert "ON CONFLICT (journal_entry_id) DO NOTHING" in str(no_doc_required._UPSERT_IGNORE)

  async def test_de_dupes_ids_and_defaults_reason_to_null(self) -> None:
    rec = RecordingSession()
    assert await no_doc_required.mark_entries_no_doc_required(rec, "c1", "u1", ["a", "a", "b"], None) == 2  # type: ignore[arg-type]
    assert rec.calls[0]["ids"] == ["a", "b"]
    assert rec.calls[0]["r"] is None

  async def test_chunks_large_id_lists_into_batches_of_500(self) -> None:
    rec = RecordingSession()
    ids = [f"id-{i}" for i in range(1200)]
    assert await no_doc_required.mark_entries_no_doc_required(rec, "c1", "u1", ids, None) == 1200  # type: ignore[arg-type]
    assert [len(c["ids"]) for c in rec.calls] == [500, 500, 200]

  async def test_throws_when_an_upsert_errors(self) -> None:
    with pytest.raises(RuntimeError, match="insert failed"):
      await no_doc_required.mark_entries_no_doc_required(RecordingSession(fail=True), "c1", "u1", ["a"], None)  # type: ignore[arg-type]


# ── update-draft-entry ───────────────────────────────────────────────────────────────────────────────────────


def balanced(s: Seeded, credit: int = 100) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-06-01",
    "description": "Utkast",
    "lines": [
      {"account_number": "6110", "debit_amount": 100, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": credit},
    ],
  }


class TestUpdateDraftEntry:
  @pytest.fixture(autouse=True)
  def _owners(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_engine_owner_stubs(monkeypatch)

  async def test_throws_journal_entry_not_found_when_the_entry_does_not_exist(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    with pytest.raises(JournalEntryNotFoundError):
      await engine.update_draft_entry(session, s.company_id, s.user_id, str(uuid4()), balanced(s))

  async def test_refuses_to_edit_a_posted_entry(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    posted = await insert_posted_journal_entry(session, s, voucher_number=1)
    with pytest.raises(CannotEditNonDraftError):
      await engine.update_draft_entry(session, s.company_id, s.user_id, str(posted), balanced(s))

  async def test_rejects_an_unbalanced_draft_before_mutating_anything(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_accounts(session, s.company_id, s.user_id, "6110", "1930")
    draft = await insert_draft_journal_entry(session, s, description="Före")
    with pytest.raises(JournalEntryNotBalancedError):
      await engine.update_draft_entry(session, s.company_id, s.user_id, str(draft), balanced(s, credit=90))
    assert (await session.execute(text("SELECT description FROM journal_entries WHERE id = :id"), {"id": draft})).scalar_one() == "Före"


# ── missing-underlag ─────────────────────────────────────────────────────────────────────────────────────────


class TestMissingUnderlag:
  async def test_treats_an_anchored_reference_from_either_lookup_as_underlag_unanchored_from_neither(self, session: AsyncSession) -> None:
    from api.tests.bookkeeping.test_journal_list_routes import supplier_invoice

    s = await seed_company(session)
    cost = (Line("6110", debit_amount=100), Line("1930", credit_amount=100))
    await insert_accounts(session, s.company_id, s.user_id, "6110")
    e = [await insert_posted_journal_entry(session, s, voucher_number=n, lines=cost) for n in (1, 2, 3)]
    anchored = await insert_document(session, s, e[0])
    await session.execute(text("UPDATE document_attachments SET is_current_version = false WHERE id = :id"), {"id": anchored})
    await supplier_invoice(session, s, document_id=anchored, registration=e[0])  # registration lookup
    await supplier_invoice(session, s, document_id=anchored, payment=e[1])  # payment lookup
    floating = await insert_document(session, s, None)
    await supplier_invoice(session, s, document_id=floating, registration=e[2])  # unanchored: neither
    assert await list_all_missing_underlag_ids(session, s.company_id, MissingUnderlagFilters()) == [str(e[2])]

  async def test_carries_the_driver_error_as_cause_alongside_the_user_facing_swedish_text(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)
    await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("6110", debit_amount=100), Line("1930", credit_amount=100)))
    driver = DBAPIError("SELECT", {}, Exception("Request-URI Too Large"))
    replace(monkeypatch, missing_underlag, "list_verifikat_missing_underlag", raises=driver)
    with pytest.raises(MissingUnderlagQueryError) as raised:
      await list_missing_underlag_page(session, s.company_id, MissingUnderlagFilters(), limit=50)
    assert raised.value.cause is driver
    assert "Request-URI" not in raised.value.user_message
