"""The skattekonto booking on the migrated database: the verifikat it writes, compared with the engine input Accounted recorded
(__tests__/skattekonto-booking.engine-input.json), and the guards that keep one event from being booked twice. The TS suites of the
booking's own rules are skatteverket.api.04's."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import posting_port
from api.invoices import service as invoices
from api.skatteverket import skattekonto_rules
from api.skatteverket.skattekonto_booking import SkattekontoBookingError, bokfor_skattekonto_transaction, bokfor_skattekonto_transactions_batch
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

FIXTURE = json.loads((Path(__file__).parent.parent / "fixtures" / "skattekonto-booking.engine-input.json").read_text(), parse_float=Decimal)
TWICE = "Skatteverket debiterade två gånger"


def recorded(scenario: dict[str, Any]) -> list[dict[str, Any]]:
  """The inputs createDraftEntry got, their fiscal period aside."""
  return [{key: value for key, value in call[4].items() if key != "fiscal_period_id"} for call in scenario["createDraftEntry"]]


async def book(books: SkattekontoBooks, *ids: str, **options: Any) -> list[dict[str, Any]]:
  result = await bokfor_skattekonto_transactions_batch(books.session, books.seeded.company_id, books.seeded.user_id, ids, **options)
  assert result["summary"]["total"] == len(ids)
  assert result["summary"]["succeeded"] == sum(row["ok"] for row in result["results"])
  return result["results"]


async def draft(books: SkattekontoBooks, row_id: str, **options: Any) -> dict[str, Any]:
  return await bokfor_skattekonto_transaction(books.session, books.seeded.company_id, books.seeded.user_id, row_id, **options)


class TestEngineInput:
  @pytest.mark.parametrize("scenario", [pytest.param(scenario, id=scenario["name"]) for scenario in FIXTURE])
  async def test_hands_the_engine_what_accounted_handed_it(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch, scenario: dict[str, Any]) -> None:
    expected = recorded(scenario)
    drafts: list[dict[str, Any]] = []
    methods: list[str | None] = []
    draft_entry, commit_entry = posting_port.draft_journal_entry, posting_port.commit_journal_entry

    async def drafting(*args: Any, input_: dict[str, Any], **kwargs: Any) -> Any:
      drafts.append({key: value for key, value in input_.items() if key != "fiscal_period_id"})
      return await draft_entry(*args, input_=input_, **kwargs)

    async def committing(*args: Any, **kwargs: Any) -> Any:
      methods.append(kwargs["commit_method"])
      return await commit_entry(*args, **kwargs)

    monkeypatch.setattr(posting_port, "draft_journal_entry", drafting)
    monkeypatch.setattr(posting_port, "commit_journal_entry", committing)

    # Accounted's fixture ran on the first seed rules; a later migration moved an aktiebolag's preliminärskatt to 2518.
    await books.session.execute(text("UPDATE skattekonto_rules SET counter_account = '2510' WHERE company_id IS NULL AND counter_account = '2518'"))
    ids = []
    for entry in expected:
      identity = entry["notes"].split("Skatteverket-id: ")[1].split(" ")[0]
      on_account = next(line for line in entry["lines"] if line["account_number"] == "1630")
      belopp = Decimal(on_account["debit_amount"]) - Decimal(on_account["credit_amount"])
      name = entry["description"].removeprefix("Skattekonto: ")
      identity_column = {} if identity == "-" else {"transaktionsidentitet": int(identity)}
      ids.append(await books.row(belopp, name, on=entry["entry_date"], row_id=entry["source_id"], **identity_column))
    options: dict[str, Any] = {}
    if "öresutjämning" in scenario["name"]:
      await books.verifikat(("1650", "4749.90", 0), ("2650", 0, "4749.90"), on="2026-06-30")
    if "twin" in scenario["name"]:
      await books.verifikat(("2510", 1000, 0), ("1630", 0, 1000), on="2026-09-12", number=17, voucher_series="A")
      options = {"allow_duplicate_ids": ids, "duplicate_reason": TWICE}

    if scenario["commitEntry"]:
      assert all(row["ok"] for row in await book(books, *ids, **options))
    else:
      await draft(books, ids[0])
    assert drafts == expected
    assert methods == [call[5] for call in scenario["commitEntry"]]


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
    assert "före företagets första räkenskapsår (som börjar 2026-01-01)" in results[4]["error_message"]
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
    assert result["error_code"] == "ALREADY_BOOKED"
    assert await books.entry_count() == 1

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


class TestRules:
  async def lines(self, books: SkattekontoBooks, belopp: Any, name: str, **row: Any) -> list[tuple[str, Decimal, Decimal]]:
    return (await books.entry((await draft(books, await books.row(belopp, name, **row)))["id"]))["lines"]

  async def settings(self, books: SkattekontoBooks, **values: Any) -> None:
    for column, value in values.items():
      await books.session.execute(text(f"UPDATE company_settings SET {column} = :v WHERE company_id = :c"), {"v": value, "c": books.seeded.company_id})

  async def test_the_avgift_follows_the_account_the_liability_sits_on(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("7510", 3142, 0), ("2730", 0, 3142), on="2026-03-25")
    assert (await self.lines(books, -3142, "Arbetsgivaravgift", on="2026-04-12"))[0][0] == "2730"

  async def test_an_enskild_firma_books_its_own_accounts_and_no_payroll_it_never_registered(self, books: SkattekontoBooks) -> None:
    await books.session.execute(text("UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c"), {"c": books.seeded.company_id})
    await self.settings(books, entity_type="enskild_firma")
    assert (await self.lines(books, -900, "Debiterad preliminärskatt"))[0][0].startswith("20")
    row_id = await books.row(-3000, "Avdragen skatt")
    [result] = await book(books, row_id)
    assert result["error_code"] == "NO_COUNTER_ACCOUNT"
    assert "arbetsgivare dragit från din privata lön" in result["error_message"]
    await self.settings(books, pays_salaries=True)
    assert (await book(books, row_id))[0]["ok"]

  async def test_the_companys_own_rule_wins_and_is_kept_as_it_is(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("1650", 4750, 0), ("2650", 0, 4750), on="2026-06-30")
    await books.doors.world.insert(
      "skattekonto_rules", company_id=books.seeded.company_id, priority=1, pattern="Moms", counter_account="2650", label="Egen", amount_min=100
    )
    assert (await self.lines(books, 4750, "Moms juli 2026", on="2026-08-26"))[1] == ("2650", 0, 4750)

  async def test_a_refund_far_from_the_receivable_and_a_decision_stay_on_2650(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("1650", 4750, 0), ("2650", 0, 4750), on="2026-06-30")
    assert (await self.lines(books, "4751.01", "Moms juli 2026", on="2026-08-26"))[1][0] == "2650"
    assert (await self.lines(books, 4750, "Beslut moms juli 2026", on="2026-09-26"))[1][0] == "2650"


class TestRotRutSetOff:
  """A kvittning under kontantmetoden is its begäran's payout (#93). invoicing's recognition and settlement are handed in."""

  @pytest.fixture
  def payout(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    request = {"id": str(uuid4()), "name": "ROT 1", "requested_total": Decimal(5000), "deduction_type": "rot"}
    lines = [
      {"account_number": "3001", "debit_amount": Decimal(0), "credit_amount": Decimal(4000), "line_description": "Försäljning"},
      {"account_number": "2611", "debit_amount": Decimal(0), "credit_amount": Decimal(1000), "line_description": "Utgående moms"},
    ]
    payout: dict[str, Any] = {
      "recognised": {"ok": True, "recognition": {"amount": Decimal(5000), "lines": lines, "invoices": []}},
      "attached": {"ok": True},
      "settled": [],
    }

    async def open_requests(*_: Any) -> list[dict[str, Any]]:
      return [request]

    async def rounding(*_: Any) -> dict[str, Any]:
      return {"rounding": Decimal(0), "invoiceCount": 1}

    async def recognition(*_: Any) -> dict[str, Any]:
      return payout["recognised"]

    async def attach(_session: Any, _company_id: Any, request_id: str, entry_id: str, amount: Decimal) -> dict[str, Any]:
      payout["settled"].append((request_id, entry_id, amount))
      return payout["attached"]

    monkeypatch.setattr(invoices, "load_open_rot_rut_payout_requests", open_requests)
    monkeypatch.setattr(invoices, "find_rot_rut_payout_match", lambda *_: {"request": request})
    monkeypatch.setattr(skattekonto_rules, "get_payout_ore_rounding", rounding)
    monkeypatch.setattr(invoices, "get_payout_recognition", recognition)
    monkeypatch.setattr(invoices, "attach_rot_rut_payout_voucher", attach)
    payout["request_id"] = request["id"]
    return payout

  async def set_off(self, books: SkattekontoBooks, method: str) -> dict[str, Any]:
    await books.session.execute(text("UPDATE company_settings SET accounting_method = :m WHERE company_id = :c"), {"m": method, "c": books.seeded.company_id})
    [result] = await book(books, await books.row(5000, "Kvittning av utbetalning för rot- och rutarbeten"))
    return result

  async def test_books_the_payouts_lines_and_settles_the_begaran(self, books: SkattekontoBooks, payout: dict[str, Any]) -> None:
    result = await self.set_off(books, "cash")
    assert result["ok"], result
    assert (await books.entry(result["journal_entry_id"]))["lines"] == [("1630", 5000, 0), ("3001", 0, 4000), ("2611", 0, 1000)]
    assert payout["settled"] == [(payout["request_id"], result["journal_entry_id"], 5000)]

  async def test_faktureringsmetoden_keeps_1513(self, books: SkattekontoBooks, payout: dict[str, Any]) -> None:
    result = await self.set_off(books, "accrual")
    assert (await books.entry(result["journal_entry_id"]))["lines"][1] == ("1513", 0, 5000)
    assert payout["settled"] == []

  async def test_an_unknown_split_books_nothing(self, books: SkattekontoBooks, payout: dict[str, Any]) -> None:
    payout["recognised"] = {"ok": False, "code": "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", "details": {}}
    assert (await self.set_off(books, "cash"))["error_code"] == "NO_COUNTER_ACCOUNT"

  async def test_a_begaran_settled_meanwhile_leaves_no_draft_behind(self, books: SkattekontoBooks, payout: dict[str, Any]) -> None:
    payout["attached"] = {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_RACE"}
    result = await self.set_off(books, "cash")
    assert (result["error_code"], await books.entry_count()) == ("ALREADY_BOOKED", 0)
    assert "ROT 1 har redan bokförts som utbetald" in result["error_message"]
