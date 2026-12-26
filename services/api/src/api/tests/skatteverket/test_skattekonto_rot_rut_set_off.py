"""A "Kvittning av utbetalning för rot- och rutarbeten" under kontantmetoden is its begäran's payout, received on the skattekonto (#93,
__tests__/skattekonto-rot-rut-set-off.test.ts). The begäran is real; invoicing's recognition and settlement are stubs, handed in here."""

from collections import defaultdict
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping.rot_rut_entries import RotRutPayoutLeg
from api.invoices import service as invoices
from api.skatteverket import skattekonto_booking
from api.skatteverket.skattekonto_booking import SkattekontoBookingError, build_skattekonto_entry
from api.skatteverket.skattekonto_rules import CounterAccount, attach_booking_suggestions, event_of, load_rule_context
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks, book, draft
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

KVITTNING = "Kvittning av utbetalning för rot- och rutarbeten"
LABEL = "Rot/rut-utbetalning kvittad på skattekontot"
LINES = [
  {"account_number": "3001", "debit_amount": Decimal(0), "credit_amount": Decimal(3000), "line_description": "Försäljning faktura 1042, ROT-avdrag"},
  {"account_number": "2611", "debit_amount": Decimal(0), "credit_amount": Decimal(750), "line_description": "Utgående moms faktura 1042, ROT-avdrag"},
]
EVENT = {
  "id": "row-1",
  "transaktionstext": KVITTNING,
  "transaktionsdatum": "2026-10-12",
  "belopp_skatteverket": Decimal(3750),
  "status": "booked",
  "journal_entry_id": None,
}


def leg(request_id: str, amount: int = 3750) -> RotRutPayoutLeg:
  return {
    "requestId": request_id,
    "requestName": "ROT 2026-09",
    "deductionType": "rot",
    "amount": Decimal(amount),
    "oreRounding": Decimal(0),
    "invoiceCount": 0,
    "recognition": {"amount": Decimal(3750), "lines": LINES},
  }


def net(lines: Sequence[dict[str, Any]]) -> dict[str, Decimal]:
  out: dict[str, Decimal] = defaultdict(Decimal)
  for line in lines:
    out[line["account_number"]] += line["debit_amount"] - line["credit_amount"]
  return dict(out)


class Payout:
  """The open begäran, and what invoicing answers about it."""

  def __init__(self, books: SkattekontoBooks, request_id: str) -> None:
    self.books = books
    self.request_id = request_id
    self.recognised: dict[str, Any] = {"ok": True, "recognition": {"amount": Decimal(3750), "lines": LINES, "invoices": []}}
    self.attached: dict[str, Any] = {"ok": True}
    self.asked: list[tuple[Any, ...]] = []
    self.settled: list[tuple[Any, ...]] = []

  async def get_payout_recognition(self, _session: Any, company_id: Any, request: Any, amount: Decimal, day: str) -> dict[str, Any]:
    self.asked.append((str(company_id), request["id"], amount, day))
    return self.recognised

  async def attach_rot_rut_payout_voucher(self, _session: Any, company_id: Any, request_id: str, entry_id: str, amount: Decimal) -> dict[str, Any]:
    self.settled.append((str(company_id), request_id, entry_id, amount))
    return self.attached

  async def resolve(self) -> CounterAccount | str:
    return await (await load_rule_context(self.books.session, self.books.seeded.company_id)).resolve(event_of(EVENT))

  async def row(self) -> str:
    return await self.books.row(3750, KVITTNING, on="2026-10-12")


@pytest_asyncio.fixture
async def payout(books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> Payout:
  await books.settings(accounting_method="cash")
  request = {"deduction_type": "rot", "name": "ROT 2026-09", "status": "submitted", "requested_total": 3750, "file_name": "rot.xml"}
  request_id = await books.doors.world.insert("rot_rut_payout_requests", company_id=books.seeded.company_id, user_id=books.seeded.user_id, **request)
  payout = Payout(books, request_id)
  monkeypatch.setattr(invoices, "get_payout_recognition", payout.get_payout_recognition)
  monkeypatch.setattr(invoices, "attach_rot_rut_payout_voucher", payout.attach_rot_rut_payout_voucher)
  return payout


class TestLines:
  async def test_the_payouts_lines_with_the_skattekonto_as_the_money_in(self) -> None:
    entry = build_skattekonto_entry(EVENT, CounterAccount("1513", LABEL, rot_rut_payout=leg("req-1")), "1630")
    assert net(entry["lines"]) == {"1630": 3750, "3001": -3000, "2611": -750}
    first = entry["lines"][0]
    assert (first["account_number"], first["debit_amount"], first["line_description"]) == ("1630", 3750, KVITTNING)
    assert entry["source_type"] == "tax_account"

  async def test_1513_keeps_the_share_already_on_it(self) -> None:
    event = {**EVENT, "belopp_skatteverket": Decimal(5000)}
    entry = build_skattekonto_entry(event, CounterAccount("1513", "x", rot_rut_payout=leg("req-1", 5000)), "1630")
    assert net(entry["lines"]) == {"1630": 5000, "1513": -1250, "3001": -3000, "2611": -750}

  async def test_a_payout_that_is_not_the_events_amount_is_refused(self) -> None:
    with pytest.raises(ValueError, match="stämmer inte"):
      build_skattekonto_entry(EVENT, CounterAccount("1513", "x", rot_rut_payout=leg("req-1", 5000)), "1630")


class TestAccount:
  async def test_carries_the_one_open_begaran_expecting_the_amount(self, books: SkattekontoBooks, payout: Payout) -> None:
    assert await payout.resolve() == CounterAccount("1513", LABEL, rot_rut_payout=leg(payout.request_id))
    assert payout.asked == [(str(books.seeded.company_id), payout.request_id, 3750, "2026-10-12")]

  async def test_stays_1513_under_faktureringsmetoden(self, books: SkattekontoBooks, payout: Payout) -> None:
    await books.settings(accounting_method="accrual")
    async with books.reads("rot_rut_payout_requests") as reads:
      assert await payout.resolve() == CounterAccount("1513", LABEL)
    assert (reads, payout.asked) == ([], [])

  async def test_stays_1513_when_no_begaran_expects_the_amount(self, books: SkattekontoBooks, payout: Payout) -> None:
    await books.execute("UPDATE rot_rut_payout_requests SET requested_total = 4000 WHERE company_id = :c")
    assert await payout.resolve() == CounterAccount("1513", LABEL)

  async def test_stays_1513_when_no_invoice_waits_for_the_share(self, payout: Payout) -> None:
    payout.recognised = {"ok": True, "recognition": None}
    assert await payout.resolve() == CounterAccount("1513", LABEL)

  async def test_none_when_the_payout_cannot_be_split_per_invoice(self, books: SkattekontoBooks, payout: Payout) -> None:
    payout.recognised = {"ok": False, "code": "ROT_RUT_SETTLE_DEDUCTION_SPLIT_UNKNOWN", "details": {}}
    assert await payout.resolve() == "none"
    assert (await book(books, await payout.row()))[0]["error_code"] == "NO_COUNTER_ACCOUNT"

  async def test_the_list_shows_the_lines_the_booking_will_write(self, books: SkattekontoBooks, payout: Payout) -> None:
    async with books.reads("company_settings") as reads:
      row, _ = await attach_booking_suggestions(books.session, books.seeded.company_id, [EVENT, EVENT])
    assert sum("accounting_method" in statement for statement in reads) == 1
    assert row["booking_suggestion"]["account"] == "1513"
    assert row["booking_suggestion"]["rot_rut_payout"] == {
      "request_id": payout.request_id,
      "request_name": "ROT 2026-09",
      "leg": leg(payout.request_id),
    }


class TestBooking:
  async def test_books_the_payouts_lines_and_settles_the_begaran(self, books: SkattekontoBooks, payout: Payout, monkeypatch: pytest.MonkeyPatch) -> None:
    async def searched(*_: Any) -> None:
      pytest.fail("there is no single counter line to search for")

    monkeypatch.setattr(skattekonto_booking, "find_direct_ledger_holders", searched)
    row_id = await payout.row()
    entry_id = str((await draft(books, row_id))["id"])
    assert (await books.entry(entry_id))["lines"] == [("1630", 3750, 0), ("3001", 0, 3000), ("2611", 0, 750)]
    assert payout.settled == [(str(books.seeded.company_id), payout.request_id, entry_id, 3750)]
    assert await books.linked(row_id) == entry_id

  async def test_a_batch_posts_it(self, books: SkattekontoBooks, payout: Payout) -> None:
    [result] = await book(books, await payout.row())
    assert result["ok"], result
    assert [entry_id for _, _, entry_id, _ in payout.settled] == [result["journal_entry_id"]]

  async def test_faktureringsmetoden_books_1513_and_settles_nothing(self, books: SkattekontoBooks, payout: Payout) -> None:
    await books.settings(accounting_method="accrual")
    entry = await draft(books, await payout.row())
    assert (await books.entry(entry["id"]))["lines"] == [("1630", 3750, 0), ("1513", 0, 3750)]
    assert payout.settled == []

  async def test_a_begaran_settled_meanwhile_refuses_the_row(self, books: SkattekontoBooks, payout: Payout) -> None:
    payout.attached = {"ok": False, "kind": "code", "code": "ROT_RUT_SETTLE_RACE"}
    row_id = await payout.row()
    with pytest.raises(SkattekontoBookingError, match="ROT 2026-09 har redan bokförts som utbetald") as refused:
      await draft(books, row_id)
    assert refused.value.code == "ALREADY_BOOKED"
    # Neither a link nor an orphan draft.
    assert (await books.linked(row_id), await books.entry_count()) == (None, 0)

  async def test_a_settlement_that_fails_books_nothing(self, books: SkattekontoBooks, payout: Payout) -> None:
    payout.attached = {"ok": False, "kind": "error", "error": "timeout"}
    [result] = await book(books, await payout.row())
    assert (result["error_code"], await books.entry_count()) == ("UNKNOWN", 0)
    assert "ROT 2026-09 kunde inte markeras som utbetald" in result["error_message"]
    assert (await books.session.execute(text("SELECT count(*) FROM skattekonto_transactions WHERE journal_entry_id IS NOT NULL"))).scalar_one() == 0
