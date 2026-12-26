"""The skattekonto booking on the migrated database: the verifikat it writes and the guards that keep one event from being booked twice
(__tests__/skattekonto-booking-batch.test.ts)."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.skatteverket import skattekonto_booking, skattekonto_match
from api.skatteverket.skattekonto_booking import SkattekontoBookingError
from api.skatteverket.skattekonto_direct import CounterLine
from api.tests.banking.conftest import refuse
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks, book, draft
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

TWICE = "Skatteverket debiterade två gånger"


def forbid(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
  async def called(*_: Any, **__: Any) -> None:
    pytest.fail(f"{name} was called")

  monkeypatch.setattr(skattekonto_booking, name, called)


def watch(monkeypatch: pytest.MonkeyPatch, name: str) -> list[tuple[Any, ...]]:
  """The arguments of every call, which goes through."""
  calls: list[tuple[Any, ...]] = []
  real = getattr(skattekonto_booking, name)

  async def watched(*args: Any) -> Any:
    calls.append(args)
    return await real(*args)

  monkeypatch.setattr(skattekonto_booking, name, watched)
  return calls


class TestBooks:
  async def test_a_batch_posts_a_verifikat_per_row_and_links_it(self, books: SkattekontoBooks) -> None:
    ids = [await books.row(-1000, "Debiterad preliminärskatt"), await books.row(1000, "Inbetalning bokförd")]
    results = await book(books, *ids)
    assert [result["voucher_number"] for result in results] == [1, 2]
    for row_id, result in zip(ids, results, strict=True):
      entry = await books.entry(result["journal_entry_id"])
      assert (entry["status"], entry["source_type"], str(entry["source_id"])) == ("posted", "tax_account", row_id)
      assert await books.linked(row_id) == result["journal_entry_id"]

  async def test_one_row_is_drafted_for_review(self, books: SkattekontoBooks) -> None:
    row_id = await books.row(-12, "Kostnadsränta")
    entry = await books.entry((await draft(books, row_id, voucher_series="S"))["id"])
    assert (entry["status"], entry["voucher_series"], entry["lines"]) == ("draft", "S", [("8423", 12, 0), ("1630", 0, 12)])
    assert await books.linked(row_id) == str(entry["id"])

  async def test_a_row_that_fails_never_stops_the_others(self, books: SkattekontoBooks) -> None:
    missing, good = str(uuid4()), await books.row(3)
    kommande = await books.row(-900, status="upcoming")
    ignored = await books.row(3, on="2026-05-04", is_ignored=True)
    unknown = await books.row(3, "Obegripligt")
    early = await books.row(3, on="2025-04-04")
    results = await book(books, missing, kommande, ignored, unknown, early, good)
    codes = ["TRANSACTION_NOT_FOUND", "NOT_SETTLED", "ROW_IGNORED", "NO_COUNTER_ACCOUNT", "PERIOD_LOCKED"]
    assert [result.get("error_code") for result in results] == [*codes, None]
    assert results[2]["error_message"] == "Transaktionen är ignorerad. Återställ den innan du bokför."
    assert "före företagets första räkenskapsår (som börjar 2026-01-01)" in results[4]["error_message"]
    assert "kan ignoreras" in results[4]["error_message"]
    assert await books.entry_count() == 1

  async def test_a_locked_period_is_named_in_swedish(self, books: SkattekontoBooks) -> None:
    row_id = await books.row(3)
    await books.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": books.seeded.fiscal_period_id})
    [result] = await book(books, row_id)
    assert result["error_code"] == "PERIOD_LOCKED"
    assert "räkenskapsperiod" in result["error_message"]
    assert await books.entry_count() == 0

  async def test_a_booked_row_is_not_booked_again(self, books: SkattekontoBooks) -> None:
    row_id = await books.row(3)
    await book(books, row_id)
    assert (await book(books, row_id))[0]["error_code"] == "ALREADY_BOOKED"
    assert await books.entry_count() == 1

  async def test_a_verifikat_for_the_row_that_lost_its_link_stops_a_second(self, books: SkattekontoBooks) -> None:
    """The database's one live verifikat per row answers, whatever the search found."""
    row_id = await books.row(3)
    await book(books, row_id)
    await books.session.execute(text("UPDATE skattekonto_transactions SET journal_entry_id = NULL WHERE id = CAST(:id AS uuid)"), {"id": row_id})
    [result] = await book(books, row_id, allow_duplicate_ids=[row_id], duplicate_reason=TWICE)
    assert (result["error_code"], result["error_message"]) == ("ALREADY_BOOKED", "Transaktionen är redan bokförd.")
    with pytest.raises(SkattekontoBookingError, match="Transaktionen är redan bokförd") as refused:
      await draft(books, row_id, duplicate_reason=TWICE)
    assert (refused.value.code, await books.entry_count()) == ("ALREADY_BOOKED", 1)
    assert await books.linked(row_id) is None

  async def test_another_refused_insert_is_not_read_as_booked(self, books: SkattekontoBooks) -> None:
    row_id = await books.row(3)
    violation = 'duplicate key value violates unique constraint "journal_entries_rot_rut_payout_live_unique"'
    async with refuse(books.session, "journal_entries", "INSERT", violation, "23505"):
      [result] = await book(books, row_id)
    assert result["error_code"] == "UNKNOWN"
    assert (await books.linked(row_id), await books.entry_count()) == (None, 0)

  async def test_a_row_linked_meanwhile_leaves_no_draft_behind(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    other = await books.verifikat(("1630", 99, 0), ("8314", 0, 99))
    row_id = await books.row(3)
    draft_entry = posting_port.draft_journal_entry

    async def link_first(*args: Any, **kwargs: Any) -> Any:
      entry = await draft_entry(*args, **kwargs)
      update = "UPDATE skattekonto_transactions SET journal_entry_id = CAST(:e AS uuid) WHERE id = CAST(:id AS uuid)"
      await books.session.execute(text(update), {"e": other, "id": row_id})
      return entry

    monkeypatch.setattr(posting_port, "draft_journal_entry", link_first)
    with pytest.raises(SkattekontoBookingError) as refused:
      await draft(books, row_id)
    assert (refused.value.code, await books.entry_count()) == ("ALREADY_BOOKED", 1)
    # The savepoint took the other link back with it: the batch races anew, and posts nothing either.
    assert (await book(books, row_id))[0]["error_code"] == "ALREADY_BOOKED"
    assert await books.entry_count() == 1

  async def test_a_draft_whose_posting_is_refused_stays_linked_for_review(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_: Any, **__: Any) -> Any:
      raise RuntimeError("Dimension saknas")

    monkeypatch.setattr(posting_port, "commit_journal_entry", refused)
    row_id = await books.row(3)
    [result] = await book(books, row_id)
    assert (result["error_code"], result["error_message"]) == ("COMMIT_FAILED", "Dimension saknas")
    assert await books.linked(row_id) == result["journal_entry_id"]
    assert (await books.entry(result["journal_entry_id"]))["status"] == "draft"


class TestGuards:
  async def refusal(self, books: SkattekontoBooks, row_id: str) -> dict[str, Any]:
    """The same answer from both doors, and nothing written by either."""
    before = await books.entry_count()
    [result] = await book(books, row_id)
    with pytest.raises(SkattekontoBookingError) as refused:
      await draft(books, row_id)
    assert (refused.value.code, refused.value.message) == (result["error_code"], result["error_message"])
    assert refused.value.holders.items() <= result.items()
    assert await books.entry_count() == before
    return result

  async def test_a_twin_points_at_koppla(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("2510", 1000, 0), ("1630", 0, 1000), on="2026-04-01", number=14)
    result = await self.refusal(books, await books.row(-1000, "Debiterad preliminärskatt"))
    assert result["error_code"] == "LEDGER_TWIN_EXISTS"
    assert [twin["journal_entry_id"] for twin in result["ledger_twins"]] == [entry_id]
    assert result["error_message"].startswith(
      "Händelsen finns redan i bokföringen: verifikat B14 (2026-04-01) innehåller den redan på konto 1630. Koppla raden"
    )

  async def test_a_summarised_verifikat_holds_the_rows(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("1630", 0, 1112), ("2510", 1100, 0), ("8423", 12, 0), on="2026-09-30")
    row_id = await books.row(-1100, "Debiterad preliminärskatt", on="2026-02-12")
    await books.row(-12, "Kostnadsränta", on="2026-07-04")
    result = await self.refusal(books, row_id)
    assert result["error_code"] == "LEDGER_COVER_EXISTS"
    assert (result["ledger_cover"]["event_count"], result["ledger_cover"]["entries"][0]["journal_entry_id"]) == (2, entry_id)

  async def test_a_payment_straight_from_the_bank_holds_the_event(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("2510", 1000, 0), ("1930", 0, 1000), on="2026-04-26", number=14)
    result = await self.refusal(books, await books.row(-1000, "Debiterad preliminärskatt", on="2026-04-12"))
    assert result["error_code"] == "LEDGER_DIRECT_EXISTS"
    assert [holder["journal_entry_id"] for holder in result["ledger_direct"]] == [entry_id]
    assert "på konto 2518 direkt mot banken" in result["error_message"]

  async def test_a_bank_payment_of_another_month_holds_nothing(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("2510", 1000, 0), ("1930", 0, 1000), on="2026-03-12")
    assert (await book(books, await books.row(-1000, "Debiterad preliminärskatt", on="2026-04-12")))[0]["ok"]

  async def test_a_reason_books_it_and_stays_in_the_notes(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("2510", 1000, 0), ("1930", 0, 1000), on="2026-04-26", number=14)
    row_id = await books.row(-1000, "Debiterad preliminärskatt", on="2026-04-12")
    assert not (await book(books, row_id, allow_duplicate_ids=[row_id], duplicate_reason="  "))[0]["ok"]
    assert not (await book(books, row_id, duplicate_reason=TWICE))[0]["ok"]
    [result] = await book(books, row_id, allow_duplicate_ids=[row_id], duplicate_reason=f" {TWICE}\n")
    notes = (await books.entry(result["journal_entry_id"]))["notes"]
    assert notes.endswith(f"Bokförd trots att bokföringen redan innehåller händelsen (B14). Skäl: {TWICE}")

  async def test_a_twin_is_named_in_full(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("1630", 3, 0), ("8314", 0, 3), number=185, description="Intäktsränta (import)")
    result = await self.refusal(books, await books.row(3))
    twin = {"journal_entry_id": entry_id, "voucher_series": "B", "voucher_number": 185, "entry_date": "2026-04-04"}
    assert result["ledger_twins"] == [{**twin, "description": "Intäktsränta (import)", "status": "posted"}]
    assert "ledger_cover" not in result
    assert "ledger_direct" not in result

  async def test_a_kommande_twin_waits_for_skatteverket(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("2510", 4000, 0), ("1630", 0, 4000), on="2026-10-01", number=185)
    row_id = await books.row(-4000, "Debiterad preliminärskatt", on="2026-10-12", status="upcoming")
    with pytest.raises(SkattekontoBookingError) as refused:
      await draft(books, row_id)
    assert refused.value.code == "LEDGER_TWIN_EXISTS"
    assert "verifikat B185 (2026-10-01)" in refused.value.message
    assert "Skatteverket har inte genomfört händelsen ännu: vänta tills den är genomförd och koppla då raden till det" in refused.value.message

  async def test_a_combined_twin_names_the_other_rows(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("2710", 3000, 0), ("2731", 4000, 0), ("1630", 0, 7000), on="2026-01-15")
    companion = await books.row(-4000, "Arbetsgivaravgift", on="2026-01-15")
    result = await self.refusal(books, await books.row(-3000, "Avdragen skatt", on="2026-01-15"))
    assert result["error_code"] == "LEDGER_TWIN_EXISTS"
    assert "Koppla raden till det tillsammans med en annan rad på skattekontot" in result["error_message"]
    [twin] = result["ledger_twins"]
    assert [row["id"] for row in twin["combined_with"]] == [companion]

  async def test_one_row_is_drafted_over_a_twin_only_for_a_reason(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.verifikat(("1630", 3, 0), ("8314", 0, 3), number=185)
    row_id = await books.row(3)
    with pytest.raises(SkattekontoBookingError) as refused:
      await draft(books, row_id, duplicate_reason="   ")
    assert (refused.value.code, await books.entry_count()) == ("LEDGER_TWIN_EXISTS", 1)
    # The twin answers: the verifikat straight against the bank are not searched.
    forbid(monkeypatch, "find_direct_ledger_holders")
    notes = (await books.entry((await draft(books, row_id, duplicate_reason=f"  {TWICE}  "))["id"]))["notes"]
    assert notes.startswith("Genererad från skattekonto-synk.")
    assert notes.endswith(f"Bokförd trots att bokföringen redan innehåller händelsen (B185). Skäl: {TWICE}")

  async def test_a_reason_for_a_row_nothing_holds_leaves_no_note(self, books: SkattekontoBooks) -> None:
    entry = await books.entry((await draft(books, await books.row(3), duplicate_reason=TWICE))["id"])
    assert "Bokförd trots" not in entry["notes"]

  async def test_a_batch_searches_once_and_books_the_rows_nothing_holds(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    await books.verifikat(("8423", 1, 0), ("1630", 0, 1), on="2026-04-03", number=185)
    await books.verifikat(("8423", 1, 0), ("1630", 0, 1), on="2026-04-06", number=186)
    held = await books.verifikat(("8423", 159, 0), ("1930", 0, 159), on="2026-04-30", number=14)
    twin, direct, clean = await books.row(-1, "Kostnadsränta"), await books.row(-159, "Kostnadsränta"), await books.row(3)
    forbid(monkeypatch, "find_ledger_twin_candidates")
    forbid(monkeypatch, "find_direct_ledger_holders")
    twin_searches = watch(monkeypatch, "find_ledger_twin_candidates_for_ids")
    direct_searches = watch(monkeypatch, "find_direct_ledger_holders_for_ids")
    async with books.reads("skattekonto_rules") as rules:
      results = await book(books, twin, direct, clean)
    assert len(rules) == 1
    assert [result.get("error_code") for result in results] == ["LEDGER_TWIN_EXISTS", "LEDGER_DIRECT_EXISTS", None]
    assert "verifikat B185 (2026-04-03) och verifikat B186 (2026-04-06)" in results[0]["error_message"]
    assert [holder["journal_entry_id"] for holder in results[1]["ledger_direct"]] == [held]
    assert [list(args[2]) for args in twin_searches] == [[twin, direct, clean]]
    # The twin has answered for its row.
    assert [args[2] for args in direct_searches] == [[direct, clean]]
    assert await books.entry_count() == 4

  async def test_an_override_is_for_the_rows_it_names(self, books: SkattekontoBooks) -> None:
    for day, number in (("2026-02-04", 185), ("2026-06-04", 186)):
      await books.verifikat(("1630", 3, 0), ("8314", 0, 3), on=day, number=number)
    approved, guarded = await books.row(3, on="2026-02-04"), await books.row(3, on="2026-06-04")
    results = await book(books, approved, guarded, allow_duplicate_ids=[approved], duplicate_reason=TWICE)
    assert [result.get("error_code") for result in results] == [None, "LEDGER_TWIN_EXISTS"]
    assert f"(B185). Skäl: {TWICE}" in (await books.entry(results[0]["journal_entry_id"]))["notes"]

  async def test_a_failed_search_books_nothing(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    row_id = await books.row(3)
    monkeypatch.setattr(skattekonto_match, "_ROW_COLUMNS", "refused")
    with pytest.raises(RuntimeError, match="Kunde inte söka kandidater"):
      await book(books, row_id)
    assert (await books.linked(row_id), await books.entry_count()) == (None, 0)

  async def test_a_payment_from_the_bank_is_named_in_full(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("8423", 159, 0), ("1930", 0, 159), on="2026-04-30", number=14, description="Avstämning skattekonto")
    result = await self.refusal(books, await books.row(-159, "Kostnadsränta"))
    holder = {"journal_entry_id": entry_id, "voucher_series": "B", "voucher_number": 14, "entry_date": "2026-04-30"}
    assert result["ledger_direct"] == [{**holder, "description": "Avstämning skattekonto", "status": "posted"}]
    assert "Händelsen finns redan i bokföringen utan skattekontot: verifikat B14 (2026-04-30)" in result["error_message"]
    assert "159,00\xa0kr på konto 8423 direkt mot banken, utan någon rad på konto 1630" in result["error_message"]
    assert "ignorera den" in result["error_message"]
    assert "ledger_twins" not in result
    assert "ledger_cover" not in result

  async def test_the_batch_searches_the_line_each_booking_would_carry(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [await books.row(-159, "Kostnadsränta"), await books.row(9), await books.row(-5, "Något okänt")]
    lines: dict[str, CounterLine | None] = {}
    search = skattekonto_booking.find_direct_ledger_holders_for_ids

    async def recording(session: Any, company_id: Any, row_ids: Any, account: str, counter_of: Any) -> Any:
      async def recorded(row: dict[str, Any]) -> CounterLine | None:
        lines[row["id"]] = await counter_of(row)
        return lines[row["id"]]

      return await search(session, company_id, row_ids, account, recorded)

    monkeypatch.setattr(skattekonto_booking, "find_direct_ledger_holders_for_ids", recording)
    await book(books, *ids)
    assert [lines[row_id] for row_id in ids] == [CounterLine("8423", Decimal(159)), CounterLine("8314", Decimal(-9)), None]

  async def test_a_row_whose_line_moved_since_the_search_searches_again(self, books: SkattekontoBooks) -> None:
    """Two refunds, one receivable: the first clears 1650, and the second then belongs on 2650, where the bank verifikat holds it."""
    await books.verifikat(("1650", 1240, 0), ("2650", 0, 1240), on="2026-06-30")
    held = await books.verifikat(("1930", 1240, 0), ("2650", 0, 1240), on="2026-08-28")
    first, second = [await books.row(1240, "Moms juli 2026", on="2026-08-26") for _ in range(2)]
    results = await book(books, first, second)
    assert [result.get("error_code") for result in results] == [None, "LEDGER_DIRECT_EXISTS"]
    assert [holder["journal_entry_id"] for holder in results[1]["ledger_direct"]] == [held]


class TestVatRefund:
  @pytest.mark.parametrize(
    ("belopp", "lines"),
    [
      pytest.param(1240, [("1630", 1240, 0), ("1650", 0, 1240)], id="the receivable"),
      pytest.param(1241, [("1630", 1241, 0), ("1650", 0, 1240), ("3740", 0, 1)], id="a krona above"),
      pytest.param(1239, [("1630", 1239, 0), ("1650", 0, 1240), ("3740", 1, 0)], id="a krona below"),
      pytest.param(1242, [("1630", 1242, 0), ("2650", 0, 1242)], id="no rounding"),
      pytest.param(-1240, [("2650", 1240, 0), ("1630", 0, 1240)], id="a charge"),
    ],
  )
  async def test_books(self, books: SkattekontoBooks, belopp: int, lines: list[tuple[str, int, int]]) -> None:
    await books.verifikat(("1650", 1240, 0), ("2650", 0, 1240), on="2026-09-30")
    row_id = await books.row(belopp, "Moms juli 2026 - sept 2026", on="2026-10-05")
    assert (await books.entry((await draft(books, row_id))["id"]))["lines"] == lines

  async def test_a_receivable_cleared_since_the_ingaende_balans_is_gone(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("1650", 900, 0), ("2650", 0, 900), on="2025-12-31")
    await books.verifikat(("1650", 900, 0), ("2099", 0, 900), on="2026-01-01", source_type="opening_balance")
    await books.verifikat(("1930", 900, 0), ("1650", 0, 900), on="2026-02-12")
    row_id = await books.row(900, "Moms juli 2026 - sept 2026", on="2026-10-05")
    assert (await books.entry((await draft(books, row_id))["id"]))["lines"][1][0] == "2650"


class TestAccount2012:
  """An enskild firma that runs its skattekonto in eget kapital (PH 175)."""

  @pytest_asyncio.fixture(autouse=True)
  async def on_2012(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    await books.settings(skattekonto_account="2012")
    await insert_accounts(books.session, books.seeded.company_id, books.seeded.user_id, "2012")

  async def test_books_the_owners_preliminarskatt_there(self, books: SkattekontoBooks) -> None:
    [result] = await book(books, await books.row(-2500, "Debiterad preliminärskatt"))
    assert result["ok"], result
    assert (await books.entry(result["journal_entry_id"]))["lines"] == [("2013", 2500, 0), ("2012", 0, 2500)]

  async def test_searches_twins_there(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("2013", 2500, 0), ("2012", 0, 2500))
    [result] = await book(books, await books.row(-2500, "Debiterad preliminärskatt"))
    assert [twin["journal_entry_id"] for twin in result["ledger_twins"]] == [entry_id]
    assert "på konto 2012" in result["error_message"]

  async def test_and_what_a_verifikat_holds(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("2013", 1100, 0), ("8423", 12, 0), ("2012", 0, 1112), on="2026-09-30")
    row_id = await books.row(-1100, "Debiterad preliminärskatt", on="2026-02-12")
    await books.row(-12, "Kostnadsränta", on="2026-07-04")
    [result] = await book(books, row_id)
    assert (result["error_code"], result["ledger_cover"]["account_number"]) == ("LEDGER_COVER_EXISTS", "2012")


class TestRules:
  async def lines(self, books: SkattekontoBooks, belopp: Any, name: str, **row: Any) -> list[tuple[str, Decimal, Decimal]]:
    return (await books.entry((await draft(books, await books.row(belopp, name, **row)))["id"]))["lines"]

  async def test_the_avgift_follows_the_account_the_liability_sits_on(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("7510", 3142, 0), ("2730", 0, 3142), on="2026-03-25")
    assert (await self.lines(books, -3142, "Arbetsgivaravgift", on="2026-04-12"))[0][0] == "2730"

  async def test_an_enskild_firma_books_its_own_accounts_and_no_payroll_it_never_registered(self, books: SkattekontoBooks) -> None:
    await books.become("enskild_firma")
    assert (await self.lines(books, -900, "Debiterad preliminärskatt"))[0][0].startswith("20")
    row_id = await books.row(-3000, "Avdragen skatt")
    [result] = await book(books, row_id)
    assert result["error_code"] == "NO_COUNTER_ACCOUNT"
    assert "arbetsgivare dragit från din privata lön" in result["error_message"]
    await books.settings(pays_salaries=True)
    assert (await book(books, row_id))[0]["ok"]

  async def test_the_companys_own_rule_wins_and_is_kept_as_it_is(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("1650", 4750, 0), ("2650", 0, 4750), on="2026-06-30")
    await books.rule("Moms", "2650", "Egen", amount_min=100)
    assert (await self.lines(books, 4750, "Moms juli 2026", on="2026-08-26"))[1] == ("2650", 0, 4750)

  async def test_a_refund_far_from_the_receivable_and_a_decision_stay_on_2650(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("1650", 4750, 0), ("2650", 0, 4750), on="2026-06-30")
    assert (await self.lines(books, "4751.01", "Moms juli 2026", on="2026-08-26"))[1][0] == "2650"
    assert (await self.lines(books, 4750, "Beslut moms juli 2026", on="2026-09-26"))[1][0] == "2650"
