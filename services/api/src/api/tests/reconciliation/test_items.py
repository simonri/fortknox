"""src/lib/reconciliation/__tests__/items.test.ts against api.reconciliation.items.

The cash account, its transactions, the junction anchors, the fiscal years and the verifikat are real rows: what the TS
answered through get_bank_reconciliation_items is what these rows make of it, and where it asserted that read's
arguments the cases assert the page the listing gives back. What the TS mocked as other functions stays replaced here:
the skattekonto status and the covering-set search (invoicing's detector is still a stub).

The cases on what reconciliation.delta.05 brings to items.ts are behind_pin on it. They reach MATCHED_PREFIX_MAX and
read_proposed_bank_rows through the module, and the candidate lines through
api.reconciliation.candidates.bank_account_unlinked_lines.

Two TS fixtures are states the schema or the read forbids: a linked row still carrying a proposal pointer
(transactions_potential_je_check requires journal_entry_id IS NULL), added to the transactions read's answer for that
one row (see `stale_pointer`), and a kronor remainder on a foreign account, added to the candidate lines' answer."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import entry_lines
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import candidates, db
from api.reconciliation import items as items_module
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.items import list_account_items
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, failing_statements, fiscal_year, junction, raise_db_error, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def at_pin(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/reconciliation/items.ts", reason)


def item(item_id: str, bucket: str) -> dict[str, Any]:
  return {
    "item_id": item_id,
    "bucket": bucket,
    "side": "external",
    "item_type": "skattekonto_transaction",
    "date": "2026-08-01",
    "description": item_id,
    "amount": 1,
    "currency": "SEK",
    "actions": [],
  }


# Two verifikat whose sum is exactly the bank row's 88 250 kr (#2293).
SET_PROPOSAL: dict[str, Any] = {
  "journal_entry_id": "e-57",
  "voucher_number": 57,
  "voucher_series": "A",
  "entry_date": "2026-07-31",
  "description": "Inbetalning 063 + Inbetalning 064",
  "entry_status": "posted",
  "confidence": 0.95,
  "reasons": ["exact_sum_same_date"],
  "vouchers": [
    {"journal_entry_id": "e-57", "voucher_number": 57, "voucher_series": "A", "entry_date": "2026-07-31", "description": "Inbetalning 063", "amount": 62500},
    {"journal_entry_id": "e-58", "voucher_number": 58, "voucher_series": "A", "entry_date": "2026-07-31", "description": "Inbetalning 064", "amount": 25750},
  ],
}


class Mocks:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.monkeypatch = monkeypatch
    self.covering = Recorder({})
    self.skv = Recorder(None)
    monkeypatch.setattr(items_module, "propose_covering_sets", self.covering)
    monkeypatch.setattr(skattekonto, "get_skattekonto_reconciliation_status", self.skv)
    self.entry_reads: list[dict[str, Any]] = []
    real_rows = db.rows

    async def rows(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
      if "voucher_series, voucher_number, description FROM journal_entries" in sql:
        self.entry_reads.append(dict(params or {}))
      return await real_rows(session, sql, params)

    monkeypatch.setattr(items_module.db, "rows", rows)


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  return Mocks(monkeypatch)


async def bank_account(session: AsyncSession, s: Seeded) -> UUID:
  return await cash_account(session, s.company_id, "1930", is_primary=True)


async def propose(session: AsyncSession, tx: UUID, journal_entry_id: UUID, method: str, confidence: str) -> None:
  await session.execute(
    text(
      "UPDATE transactions SET potential_journal_entry_id = :je, potential_match_method = :m, potential_match_confidence = CAST(:conf AS numeric) WHERE id = :t"
    ),
    {"je": journal_entry_id, "m": method, "conf": confidence, "t": tx},
  )


async def matched_rows(session: AsyncSession, s: Seeded, cash: UUID, count: int) -> list[str]:
  """`count` bank rows linked to verifikat of their own, newest first: -1 kr each, from 2026-07-20 back."""
  out: list[str] = []
  for n in range(count):
    on = date(2026, 7, 20 - n)
    je = await entry(session, s, 100 + n, bank_lines(-1), on=on)
    out.append(str(await transaction(session, s, -1, on, journal_entry_id=je, cash_account_id=cash)))
  return out


async def euro_books(session: AsyncSession, s: Seeded) -> tuple[UUID, dict[str, str]]:
  """A EUR account on 1932 and four verifikat on it that no bank row explains, by name."""
  await bank_account(session, s)
  cash = await cash_account(session, s.company_id, "1932", currency="EUR")
  books: dict[str, tuple[L, ...]] = {
    "fee": (L("1932", credit_amount="1.5", currency="EUR", amount_in_currency="0.13"), L("6570", debit_amount="1.5")),
    "kronor": (L("1932", debit_amount=1150), L("3001", credit_amount=1150)),
    "two": (
      L("1932", debit_amount=2300, currency="EUR", amount_in_currency=200),
      L("1932", credit_amount=575, currency="EUR", amount_in_currency=50),
      L("3001", credit_amount=1725),
    ),
    "part": (L("1932", debit_amount=2300, currency="EUR", amount_in_currency=200), L("3001", credit_amount=2300)),
  }
  entries = {name: str(await entry(session, s, number, lines, on=date(2026, 8, 18))) for number, (name, lines) in enumerate(books.items(), 231)}
  return cash, entries


class FailingRead:
  """entry_lines' chunk read (the lines' own currency columns), counted and failing as a timed-out statement."""

  def __init__(self) -> None:
    self.reads = 0

  async def __call__(self, session: AsyncSession, *_: Any, **__: Any) -> Any:
    self.reads += 1
    await raise_db_error(session, "statement timeout", "57014")


def by_id(result: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
  assert result is not None
  return {i["item_id"]: i for i in result["items"]}


class TestListAccountItems:
  async def test_returns_none_for_an_invalid_key(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    assert await list_account_items(session, tenant.company_id, "nope") is None

  async def test_pages_skattekonto_buckets_in_work_order_and_carries_the_older_count(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.skv.result = SkattekontoReconciliationResult(
      status={},
      older_unmatched_count=2,
      items={
        "proposed": [item("p1", "proposed")],
        "unmatched_external": [item("u1", "unmatched_external"), item("u2", "unmatched_external")],
        "unmatched_ledger": [item("l1", "unmatched_ledger")],
        "matched": [item("m1", "matched")],
        "ignored": [],
        "upcoming": [],
      },
    )

    first = await list_account_items(session, tenant.company_id, "skattekonto", limit=3, offset=0)
    assert first is not None
    assert [i["item_id"] for i in first["items"]] == ["p1", "u1", "u2"]
    assert (first["count"], first["total_count"], first["has_more"], first["next_offset"], first["older_unmatched_count"]) == (3, 5, True, 3, 2)

    page2 = await list_account_items(session, tenant.company_id, "skattekonto", limit=3, offset=3)
    assert page2 is not None
    assert [i["item_id"] for i in page2["items"]] == ["l1", "m1"]
    assert page2["has_more"] is False

    only_ledger = await list_account_items(session, tenant.company_id, "skattekonto", bucket="unmatched_ledger")
    assert only_ledger is not None
    assert [i["item_id"] for i in only_ledger["items"]] == ["l1"]
    assert mocks.skv.calls[-1] == ((session, tenant.company_id), {"today": None, "window_from": None, "window_to": None})

  @at_pin("before_history on the skattekonto")
  async def test_lists_skattekonto_rows_before_the_history_only_by_name_and_says_how_many_there_are_on_every_listing(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    # crm#1153
    mocks.skv.result = SkattekontoReconciliationResult(
      status={"skattekonto": {"history_start": "2026-01-01", "before_history_count": 2, "before_history_total": 400}},
      items={
        "proposed": [],
        "unmatched_external": [item("u1", "unmatched_external")],
        "unmatched_ledger": [],
        "matched": [item("m1", "matched")],
        "ignored": [],
        "upcoming": [],
        "before_history": [item("b1", "before_history"), item("b2", "before_history")],
      },
    )
    summary = {"count": 2, "total": 400, "history_start": "2026-01-01"}

    # The default listing (the page, v1) is the bridge's rows only, as before.
    everything = await list_account_items(session, tenant.company_id, "skattekonto")
    assert everything is not None
    assert [i["item_id"] for i in everything["items"]] == ["u1", "m1"]
    assert (everything["total_count"], everything["has_more"], everything["before_history"]) == (2, False, summary)

    open_rows = await list_account_items(session, tenant.company_id, "skattekonto", bucket="unmatched_external")
    assert open_rows is not None
    assert [i["item_id"] for i in open_rows["items"]] == ["u1"]
    assert open_rows["before_history"] == summary

    before = await list_account_items(session, tenant.company_id, "skattekonto", bucket="before_history")
    assert before is not None
    assert [i["item_id"] for i in before["items"]] == ["b1", "b2"]
    assert (before["total_count"], before["before_history"]) == (2, summary)

  async def test_carries_no_before_history_block_when_no_row_is_before_the_history(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    mocks.skv.result = SkattekontoReconciliationResult(
      status={"skattekonto": {"history_start": "2026-01-01", "before_history_count": 0, "before_history_total": 0}},
      items={b: [] for b in ("proposed", "unmatched_external", "unmatched_ledger", "matched", "ignored", "upcoming", "before_history")},
    )
    everything = await list_account_items(session, tenant.company_id, "skattekonto")
    assert everything is not None
    assert "before_history" not in everything

  async def test_buckets_bank_transactions_by_ignored_linked_proposed_open_and_nets_unlinked_ledger_lines_per_entry(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await bank_account(session, tenant)
    e1 = await entry(session, tenant, 1, (L("1930", credit_amount=31200), L("7010", debit_amount=31200)), on=date(2026, 8, 3))
    e2 = await entry(session, tenant, 2, (L("1930", debit_amount=2400), L("3001", credit_amount=2400)), on=date(2026, 8, 2))
    e_junc_a = await entry(session, tenant, 3, bank_lines(-500), on=date(2026, 7, 31))
    # The supplementary link's verifikat books nothing on 1930.
    e_junc_b = await entry(session, tenant, 4, (L("2440", debit_amount=200), L("5010", credit_amount=200)), on=date(2026, 7, 31))
    # Two lines on 1930 that no bank row explains: one row, netted.
    split_lines = (L("1930", credit_amount=600), L("1930", credit_amount=400), L("5410", debit_amount=1000))
    e_3 = await entry(session, tenant, 231, split_lines, on=date(2026, 8, 18), description="Elgiganten")
    t_ign = await transaction(session, tenant, -10, date(2026, 8, 4), description="Dubblett", is_ignored=True, cash_account_id=cash)
    t_link = await transaction(session, tenant, -31200, date(2026, 8, 3), description="Lön", journal_entry_id=e1, cash_account_id=cash)
    t_prop = await transaction(session, tenant, 2400, date(2026, 8, 2), description="Swish", merchant_name="Swish 123", cash_account_id=cash)
    await propose(session, t_prop, e2, "auto_fuzzy", "0.82")
    t_open = await transaction(session, tenant, -1046, date(2026, 8, 1), description="Elgiganten", cash_account_id=cash)
    # Anchored only through transaction_voucher_links (a 1:N split): matched, pointer NULL.
    t_junc = await transaction(session, tenant, -500, date(2026, 7, 31), description="Samlingsverifikat", cash_account_id=cash)
    await junction(session, tenant, t_junc, e_junc_a, -500)
    await junction(session, tenant, t_junc, e_junc_b, -200, role="other")

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50)
    items = by_id(result)

    prop = items[str(t_prop)]
    assert (prop["bucket"], prop["description"], prop["proposal"]["journal_entry_id"], prop["proposal"]["confidence"]) == (
      "proposed",
      "Swish 123",
      str(e2),
      0.82,
    )
    assert (items[str(t_open)]["bucket"], items[str(t_open)]["actions"]) == ("unmatched_external", ["book", "match", "ignore"])
    link = items[str(t_link)]
    assert (link["bucket"], link["linked_journal_entry_id"], link["actions"]) == ("matched", str(e1), ["unmatch"])
    assert (items[str(t_ign)]["bucket"], items[str(t_ign)]["actions"]) == ("ignored", ["unignore"])
    # A split row reports the first bank_line verifikat, not None (crm#48).
    junc = items[str(t_junc)]
    assert (junc["bucket"], junc["linked_journal_entry_id"], junc["actions"]) == ("matched", str(e_junc_a), ["unmatch"])
    ledger = items[str(e_3)]
    assert (ledger["bucket"], ledger["side"], ledger["amount"], ledger["voucher_number"]) == ("unmatched_ledger", "ledger", -1000, 231)
    # Not in the TS, whose ledger read was canned: the proposed verifikat is not linked yet, so it is listed too.
    assert items[str(e2)]["bucket"] == "unmatched_ledger"
    # Work order: proposed, unmatched external, unmatched ledger, ignored, upcoming, matched.
    assert result is not None
    assert [i["bucket"] for i in result["items"]] == ["proposed", "unmatched_external", "unmatched_ledger", "unmatched_ledger", "ignored", "matched", "matched"]
    assert result["total_count"] == 7
    # Only the rows nothing explains yet are searched for a covering set.
    assert len(mocks.covering.calls) == 1
    (_, _, account, rows), _ = mocks.covering.calls[0]
    assert (account["ledger_account"], account["currency"]) == ("1930", "SEK")
    assert [r["id"] for r in rows] == [str(t_open)]

  @at_pin("isUnlinkableBankLink")
  async def test_a_row_booked_from_itself_offers_no_unmatch(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    """The bucket case's t-booked: no reconciliation method, so Koppla bort refuses it (unlinkReconciliation, PH 194)."""
    cash = await bank_account(session, tenant)
    e_7 = await entry(session, tenant, 7, bank_lines(-8000), on=date(2026, 7, 30))
    t_booked = await transaction(
      session, tenant, -8000, date(2026, 7, 30), description="Hyra", journal_entry_id=e_7, cash_account_id=cash, reconciliation_method=None
    )
    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50))
    booked = items[str(t_booked)]
    assert (booked["bucket"], booked["linked_journal_entry_id"], booked["actions"]) == ("matched", str(e_7), [])

  @at_pin("the ledger side in the account's currency")
  async def test_lists_a_verifikat_on_a_foreign_account_in_the_accounts_currency_and_in_kronor_only_when_its_lines_state_no_amount_in_it(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The bank rows of a EUR account are in EUR. The candidate lines carry kronor only: a 0.13 EUR bank fee is booked
    # as 1.50 kr, and listing that figure as EUR put the two sides an exchange rate apart.
    cash, entries = await euro_books(session, tenant)
    real_lines = candidates.bank_account_unlinked_lines

    async def settled_in_part(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
      # Settled in part by 1:N slices: 400 kr of it is still open.
      found = await real_lines(*args, **kwargs)
      return [{**line, "remaining_amount": Decimal(400)} if str(line["journal_entry_id"]) == entries["part"] else line for line in found]

    monkeypatch.setattr(candidates, "bank_account_unlinked_lines", settled_in_part)

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50, bucket="unmatched_ledger"))

    listed = {name: (items[i]["side"], items[i]["amount"], items[i]["currency"]) for name, i in entries.items()}
    assert listed == {
      "fee": ("ledger", Decimal("-0.13"), "EUR"),
      "two": ("ledger", 150, "EUR"),
      # No amount in EUR on its line: the kronor figure, said to be kronor.
      "kronor": ("ledger", 1150, "SEK"),
      # What is left open is known in kronor only: not its full 200 EUR.
      "part": ("ledger", 400, "SEK"),
    }

  @at_pin("the ledger side in the account's currency")
  async def test_lists_a_foreign_accounts_verifikat_in_kronor_said_to_be_kronor_when_their_currency_cannot_be_read(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    cash, entries = await euro_books(session, tenant)
    monkeypatch.setattr(entry_lines, "_fetch_line_chunk", FailingRead())

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50, bucket="unmatched_ledger"))

    assert (items[entries["fee"]]["amount"], items[entries["fee"]]["currency"]) == (Decimal("-1.5"), "SEK")

  async def test_reads_no_line_currency_for_a_sek_account_its_verifikat_are_in_kronor_already(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    cash = await bank_account(session, tenant)
    e_3 = await entry(session, tenant, 231, bank_lines(-600), on=date(2026, 8, 18), description="Elgiganten")
    currency_read = FailingRead()
    monkeypatch.setattr(entry_lines, "_fetch_line_chunk", currency_read)

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50, bucket="unmatched_ledger"))

    assert (items[str(e_3)]["amount"], items[str(e_3)]["currency"]) == (-600, "SEK")
    assert currency_read.reads == 0

  async def test_ends_the_page_before_the_matched_bucket_starts(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await bank_account(session, tenant)
    t_1 = await transaction(session, tenant, -1, date(2026, 8, 2), cash_account_id=cash)
    t_2 = await transaction(session, tenant, -2, date(2026, 8, 1), cash_account_id=cash)
    await matched_rows(session, tenant, cash, 3)

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=2)

    assert result is not None
    assert [i["item_id"] for i in result["items"]] == [str(t_1), str(t_2)]
    assert (result["count"], result["total_count"], result["has_more"], result["next_offset"]) == (2, 5, True, 2)

  # The second run puts the page past what the first read returns ahead, so the matched slice is read on its own.
  @pytest.mark.parametrize("prefix", [None, 1])
  async def test_pages_into_the_matched_rows_at_the_offset_the_earlier_buckets_leave(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch, prefix: int | None
  ) -> None:
    if prefix is not None:
      monkeypatch.setattr(items_module, "MATCHED_PREFIX_MAX", prefix, raising=False)
    cash = await bank_account(session, tenant)
    await transaction(session, tenant, -1, date(2026, 8, 2), cash_account_id=cash)
    matched = await matched_rows(session, tenant, cash, 5)

    # The open row is item 0, the matched rows items 1-5: offset 2 is matched row 1.
    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=2, offset=2)

    assert result is not None
    assert [i["item_id"] for i in result["items"]] == matched[1:3]
    assert (result["count"], result["total_count"], result["has_more"], result["next_offset"]) == (2, 6, True, 4)
    last = await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=2, offset=4)
    assert last is not None
    assert [i["item_id"] for i in last["items"]] == matched[3:]
    assert last["has_more"] is False

  async def test_reads_the_matched_slice_when_the_matched_bucket_is_the_one_asked_for(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash = await bank_account(session, tenant)
    await transaction(session, tenant, -1, date(2026, 8, 2), cash_account_id=cash)
    matched = await matched_rows(session, tenant, cash, 3)

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="matched", limit=1, offset=1)

    assert result is not None
    assert [i["item_id"] for i in result["items"]] == [matched[1]]
    assert (result["total_count"], result["has_more"], result["next_offset"]) == (3, True, 2)

  async def test_shows_the_verifikat_a_1_1_proposal_points_at_read_in_the_same_batch_as_the_linked_ones(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    cash = await bank_account(session, tenant)
    e1 = await entry(session, tenant, 11, (L("1930", credit_amount=31200), L("7010", debit_amount=31200)), on=date(2026, 8, 5), description="Lön augusti")
    e2 = await entry(session, tenant, 12, (L("1930", credit_amount=1250), L("6110", debit_amount=1250)), on=date(2026, 8, 3), description="Kontorsvaror")
    e_stale = await entry(session, tenant, 9, (L("1930", credit_amount=7), L("6110", debit_amount=7)), on=date(2026, 7, 30), description="Annat verifikat")
    # A verifikat the company-scoped read does not return: another company's.
    other = await seed_company(session)
    e_missing = await entry(session, other, 1, (L("1930", credit_amount=40), L("6110", debit_amount=40)))
    t_link = await transaction(session, tenant, -31200, date(2026, 8, 5), description="Lön", journal_entry_id=e1, cash_account_id=cash)
    # Booked by hand a day after the bank debit; the matcher proposed it at 0.85.
    t_prop = await transaction(session, tenant, -1250, date(2026, 8, 2), description="KORTKÖP KONTORSVAROR", cash_account_id=cash)
    await propose(session, t_prop, e2, "auto_date_range", "0.85")
    t_gone = await transaction(session, tenant, -40, date(2026, 8, 1), description="Okänd", cash_account_id=cash)
    await propose(session, t_gone, e_missing, "auto_fuzzy", "0.75")
    stale_pointer(monkeypatch, str(t_link), str(e_stale))
    # The proposed verifikat is not linked yet, so the ledger side still lists it.

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50))

    # The verifikat's own label, text and date, not the bank date and an empty text.
    prop = items[str(t_prop)]
    assert (prop["bucket"], prop["date"]) == ("proposed", "2026-08-02")
    assert {k: prop["proposal"][k] for k in ("journal_entry_id", "voucher_series", "voucher_number", "entry_date", "description", "confidence", "reasons")} == {
      "journal_entry_id": str(e2),
      "voucher_series": "A",
      "voucher_number": 12,
      "entry_date": "2026-08-03",
      "description": "Kontorsvaror",
      "confidence": 0.85,
      "reasons": ["auto_date_range"],
    }
    # A verifikat the read does not return keeps the fallback instead of failing the list.
    gone = items[str(t_gone)]["proposal"]
    assert {k: gone[k] for k in ("journal_entry_id", "voucher_series", "voucher_number", "entry_date", "description")} == {
      "journal_entry_id": str(e_missing),
      "voucher_series": None,
      "voucher_number": None,
      "entry_date": "2026-08-01",
      "description": "",
    }
    link = items[str(t_link)]
    assert link["linked_entry"] == {"entry_date": "2026-08-05", "voucher_series": "A", "voucher_number": 11, "description": "Lön augusti"}
    # Only live proposals are filled in: the stale pointer on the matched row keeps its fallback.
    assert link["bucket"] == "matched"
    assert (link["proposal"]["journal_entry_id"], link["proposal"]["voucher_number"], link["proposal"]["description"]) == (str(e_stale), None, "")
    # One journal_entries read serves the linked row and both live proposals.
    assert len(mocks.entry_reads) == 1
    assert sorted(mocks.entry_reads[0]["ids"]) == sorted([str(e1), str(e2), str(e_missing)])
    # The API bucket is unchanged: the proposed verifikat is still unmatched ledger, so a proposal can be overridden.
    ledger = items[str(e2)]
    assert (ledger["bucket"], ledger["voucher_number"], ledger["amount"]) == ("unmatched_ledger", 12, -1250)

  async def test_moves_a_bank_row_a_covering_set_explains_into_proposed_with_every_voucher_on_the_proposal(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    # #2293
    cash = await bank_account(session, tenant)
    t_bg = await transaction(session, tenant, 88250, date(2026, 7, 31), description="BGGIRERING 03447786", cash_account_id=cash)
    t_lonely = await transaction(session, tenant, -999, date(2026, 7, 30), description="BGGIRERING 03447786", cash_account_id=cash)
    mocks.covering.result = {str(t_bg): SET_PROPOSAL}

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50)
    items = by_id(result)

    assert (items[str(t_bg)]["bucket"], items[str(t_bg)]["proposal"], items[str(t_bg)]["actions"]) == ("proposed", SET_PROPOSAL, ["match", "book", "ignore"])
    assert (items[str(t_lonely)]["bucket"], items[str(t_lonely)]["proposal"]) == ("unmatched_external", None)
    assert result is not None
    assert [i["item_id"] for i in result["items"]] == [str(t_bg), str(t_lonely)]
    # A set proposal already carries its verifikat: no extra read for it.
    assert mocks.entry_reads == []

  @at_pin("readProposedBankRows")
  async def test_reads_for_use_proposals_exactly_the_rows_the_listing_puts_in_proposed_sum_matched_ones_included(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    # crm#1668
    cash = await bank_account(session, tenant)
    e_9 = await entry(session, tenant, 9, bank_lines(-400), on=date(2026, 7, 21))
    e_10 = await entry(session, tenant, 10, bank_lines(5), on=date(2026, 7, 29))
    t_bg = await transaction(session, tenant, 88250, date(2026, 7, 31), cash_account_id=cash)
    t_1to1 = await transaction(session, tenant, -400, date(2026, 7, 20), cash_account_id=cash)
    await propose(session, t_1to1, e_9, "auto_date_range", "0.85")
    await transaction(session, tenant, -999, date(2026, 7, 30), cash_account_id=cash)
    t_ign = await transaction(session, tenant, 5, date(2026, 7, 29), is_ignored=True, cash_account_id=cash)
    await propose(session, t_ign, e_10, "auto_exact", "0.95")
    # A linked row is no proposal, and a row dated long before today is read all the same: the whole account, no window.
    await matched_rows(session, tenant, cash, 1)
    mocks.covering.result = {str(t_bg): SET_PROPOSAL}

    listed = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="proposed")
    proposed = await items_module.read_proposed_bank_rows(session, tenant.company_id, str(cash))

    assert listed is not None and proposed is not None
    assert [r["transaction_id"] for r in proposed] == [i["item_id"] for i in listed["items"]]
    assert [(r["transaction_id"], r["proposal"]["reasons"][0], r["proposal"]["confidence"]) for r in proposed] == [
      (str(t_bg), "exact_sum_same_date", 0.95),
      (str(t_1to1), "auto_date_range", 0.85),
    ]
    assert [(r["date"], r["method"]) for r in proposed] == [("2026-07-31", "exact_sum_same_date"), ("2026-07-20", "auto_date_range")]
    assert [v["journal_entry_id"] for v in proposed[0]["proposal"]["vouchers"]] == ["e-57", "e-58"]

  @at_pin("readProposedBankRows")
  async def test_answers_none_for_an_account_that_is_not_the_companys(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    other = await cash_account(session, (await seed_company(session)).company_id, "1930")
    assert await items_module.read_proposed_bank_rows(session, tenant.company_id, str(other)) is None

  async def test_keeps_a_set_explained_row_out_of_unmatched_external_and_skips_the_search_when_neither_open_bucket_is_wanted(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await bank_account(session, tenant)
    t_bg = await transaction(session, tenant, 88250, date(2026, 7, 31), description="BGGIRERING", cash_account_id=cash)
    mocks.covering.result = {
      str(t_bg): {
        "journal_entry_id": "e-57",
        "voucher_number": 57,
        "voucher_series": "A",
        "entry_date": "2026-07-31",
        "description": "",
        "entry_status": "posted",
        "confidence": 0.95,
        "reasons": ["exact_sum_same_date"],
        "vouchers": [],
      }
    }

    unmatched = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_external")
    assert unmatched is not None
    assert unmatched["items"] == []
    assert len(mocks.covering.calls) == 1

    matched = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="matched")
    assert matched is not None
    assert matched["items"] == []
    assert len(mocks.covering.calls) == 1

  async def test_lists_the_matched_rows_the_read_puts_in_the_window_as_the_status_counts_them(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await bank_account(session, tenant)
    e_a = await entry(session, tenant, 1, (L("1930", credit_amount=5000), L("5010", debit_amount=5000)), on=date(2026, 8, 5))
    e_6 = await entry(session, tenant, 6, (L("1930", debit_amount=25000), L("2081", credit_amount=25000)), on=date(2026, 8, 1))
    t_in = await transaction(session, tenant, -5000, date(2026, 8, 5), description="Insättning", journal_entry_id=e_a, cash_account_id=cash)
    # Dated before the window, linked to a verifikat inside it.
    t_pre = await transaction(session, tenant, 25000, date(2026, 7, 17), description="Insättning", journal_entry_id=e_6, cash_account_id=cash)

    res = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="matched", window_from="2026-07-30", window_to="2027-06-30")

    assert res is not None
    assert [i["item_id"] for i in res["items"]] == [str(t_in), str(t_pre)]
    assert (res["items"][1]["bucket"], res["items"][1]["linked_journal_entry_id"]) == ("matched", str(e_6))

  @at_pin("stale bank anchors")
  async def test_offers_ignorera_on_a_hand_made_row_booked_without_the_bank_and_nothing_new_on_a_normal_booking(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    # PH 214
    cash = await bank_account(session, tenant)
    e_sale = await entry(session, tenant, 1, (L("1580", debit_amount="3797.5"), L("3001", credit_amount="3797.5")), on=date(2026, 8, 12))
    e_rent = await entry(session, tenant, 2, bank_lines(-8000), on=date(2026, 8, 10))
    e_1 = await entry(session, tenant, 3, bank_lines(-31200, other="7010"), on=date(2026, 8, 5))
    # A sale typed in as a transaction, booked on the clearing account (1580) before assert_bank_anchor_journal refused
    # a booking without a line on the bank account.
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    t_sale = await transaction(session, tenant, "3797.5", date(2026, 8, 12), description="Försäljning", journal_entry_id=e_sale, reconciliation_method=None)
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    # A normal booking from the row: credit 1930.
    t_rent = await transaction(
      session, tenant, -8000, date(2026, 8, 10), description="Hyra", journal_entry_id=e_rent, cash_account_id=cash, reconciliation_method=None
    )
    # A link (not a booking) keeps its Koppla bort.
    t_link = await transaction(session, tenant, -31200, date(2026, 8, 5), description="Lön", journal_entry_id=e_1, cash_account_id=cash)

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="matched"))

    assert {i: (items[str(i)]["bucket"], items[str(i)]["actions"]) for i in (t_sale, t_rent, t_link)} == {
      t_sale: ("matched", ["ignore"]),
      t_rent: ("matched", []),
      t_link: ("matched", ["unmatch"]),
    }

  @at_pin("openAmountByEntry over the candidate lines' remaining_amount")
  async def test_lists_a_partially_allocated_verifikat_with_only_its_remainder(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    # Agent feedback seq 854089: -300 on 1930, of which a 1:N slice settles -100.
    cash = await bank_account(session, tenant)
    e_part = await entry(session, tenant, 7, bank_lines(-300, other="2440"), on=date(2026, 8, 5), source_type="supplier_invoice_paid")
    e_credit = await entry(session, tenant, 8, bank_lines(200, other="2440"), on=date(2026, 8, 5), source_type="supplier_invoice_paid")
    await part_settled(session, tenant, cash, e_part, -100)

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_ledger"))

    assert {i: (it["bucket"], it["amount"]) for i, it in items.items()} == {
      str(e_part): ("unmatched_ledger", -200),
      str(e_credit): ("unmatched_ledger", 200),
    }

  @at_pin("ib_eligible")
  async def test_offers_mark_som_ib_only_on_a_manual_or_imported_verifikat_dated_on_a_fiscal_year_start_with_no_bank_link(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    # Agent feedback seq 878478.
    cash = await bank_account(session, tenant)
    year_2025 = await fiscal_year(session, tenant, 2025)
    lines = bank_lines(5000)
    e_ib = await entry(session, tenant, 1, lines, on=date(2026, 1, 1))
    e_ib_sie = await entry(session, tenant, 1, lines, on=date(2025, 1, 1), source_type="import", fiscal_period_id=year_2025)
    # A rättelse dated mid-year: a movement, never an IB.
    e_rattelse = await entry(session, tenant, 17, lines, on=date(2026, 9, 21))
    # Year start, but booked by a flow mark_entry_as_opening_balance refuses to re-tag.
    e_bank = await entry(session, tenant, 2, lines, on=date(2026, 1, 1), source_type="supplier_invoice_paid")
    # Year start, but 1:N slices already settle part of it.
    e_part = await entry(session, tenant, 3, lines, on=date(2026, 1, 1))
    await part_settled(session, tenant, cash, e_part, 4000)
    # The bank's history covers both years, so no verifikat is dated before it.
    await transaction(session, tenant, 1, date(2025, 1, 1), is_ignored=True, cash_account_id=cash)

    items = by_id(await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_ledger"))

    assert {i: it["ib_eligible"] for i, it in items.items()} == {
      str(e_ib): True,
      str(e_ib_sie): True,
      str(e_rattelse): False,
      str(e_bank): False,
      str(e_part): False,
    }

  async def test_returns_none_for_an_unknown_cash_account(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await cash_account(session, (await seed_company(session)).company_id, "1930", account_id=(unknown := uuid4()))
    # Another company's account is unknown to this one, as is a random id.
    assert await list_account_items(session, tenant.company_id, f"bank:{unknown}") is None
    assert await list_account_items(session, tenant.company_id, f"bank:{uuid4()}") is None

  async def test_raises_when_the_rows_cannot_be_read_rather_than_offering_bokfor_on_a_booked_row(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await bank_account(session, tenant)
    async with failing_statements(session, r"\btransactions\b", "boom", "P0001"):
      with pytest.raises(Exception, match="Kunde inte hämta transaktioner: .*boom"):
        await list_account_items(session, tenant.company_id, f"bank:{cash}")

  async def test_nets_an_unlinked_ledger_line_as_the_ts_doubles_do(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Not in items.test.ts: pins items.ts' roundOre(Number(debit) - Number(credit)). The columns are unbounded
    # numeric; 637.88 - 612.845 is 25.034999999999968 in doubles (25.03), where the exact 25.035 rounds to 25.04. A
    # line with both sides cannot be stored, so the read's answer is canned.
    cash = await bank_account(session, tenant)
    line = {
      "line_id": "l1",
      "journal_entry_id": "e-9",
      "debit_amount": Decimal("637.88"),
      "credit_amount": Decimal("612.845"),
      "line_description": None,
      "entry_date": "2026-08-18",
      "voucher_number": 9,
      "voucher_series": "A",
      "entry_description": "Delbetalning",
      "source_type": "manual",
      "remaining_amount": None,
      "linked_elsewhere": False,
    }
    second = {**line, "line_id": "l2", "debit_amount": Decimal("0.004"), "credit_amount": 0}
    # The read is fetch_unlinked_gl_lines today and the candidate lines at the pin (reconciliation.delta.05).
    read = Recorder([line, second])
    monkeypatch.setattr(bank, "fetch_unlinked_gl_lines", read)
    monkeypatch.setattr(candidates, "bank_account_unlinked_lines", read)

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_ledger")

    assert by_id(result)["e-9"]["amount"] == Decimal("25.03")


class TestVerifikatBeforeTheBankHistory:
  """crm#1221. The bank's first row is 2026-07-17: two verifikat of an imported year are dated before it, one after."""

  async def books(self, session: AsyncSession, s: Seeded) -> tuple[UUID, str, str, str]:
    cash = await bank_account(session, s)
    e_sie_1 = await entry(session, s, 12, bank_lines(5000), on=date(2026, 3, 10), source_type="import", description="Kundbetalning")
    e_sie_2 = await entry(session, s, 40, bank_lines(-2000), on=date(2026, 5, 20), source_type="import", description="Hyra")
    e_open = await entry(session, s, 7, bank_lines(-50000), on=date(2026, 8, 1), description="Överföring")
    await transaction(session, s, 10, date(2026, 7, 17), cash_account_id=cash)
    return cash, str(e_sie_1), str(e_sie_2), str(e_open)

  @at_pin("before_history on a bank account")
  async def test_lists_them_only_by_name_as_review_rows_and_says_how_many_there_are_on_every_bank_listing(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash, e_sie_1, e_sie_2, e_open = await self.books(session, tenant)
    window = {"window_from": "2026-01-01", "window_to": "2026-10-15"}
    summary = {"count": 2, "total": 3000, "history_start": "2026-07-17"}

    before = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="before_history", **window)
    assert before is not None
    assert [i["item_id"] for i in before["items"]] == [e_sie_1, e_sie_2]
    first = before["items"][0]
    assert (first["bucket"], first["side"], first["before_history"], first["amount"], first["actions"]) == (
      "before_history",
      "ledger",
      True,
      5000,
      ["review"],
    )
    assert before["before_history"] == summary

    open_rows = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_ledger", **window)
    assert open_rows is not None
    # The verifikat inside the history stays work; the two before it are not.
    assert [i["item_id"] for i in open_rows["items"]] == [e_open]
    assert open_rows["before_history"] == summary

  async def test_splits_nothing_when_the_window_starts_inside_the_history_or_ends_before_it(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash, e_sie_1, e_sie_2, e_open = await self.books(session, tenant)
    for window_from, window_to, expected in (("2026-08-01", "2026-08-31", [e_open]), ("2026-01-01", "2026-06-30", [e_sie_1, e_sie_2])):
      result = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_ledger", window_from=window_from, window_to=window_to)
      assert result is not None
      assert [i["item_id"] for i in result["items"]] == expected
      assert "before_history" not in result

  async def test_carries_no_ledger_side_when_no_ledger_bucket_is_asked_for(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    cash, *_ = await self.books(session, tenant)
    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_external")
    assert result is not None
    assert [i["side"] for i in result["items"]] == ["external"]
    assert "before_history" not in result


async def part_settled(session: AsyncSession, s: Seeded, cash: UUID, journal_entry_id: UUID, amount: int) -> None:
  """A bank row split 1:N, one of its slices settling `amount` of the verifikat."""
  row = await transaction(session, s, amount, date(2026, 8, 5), cash_account_id=cash)
  await junction(session, s, row, journal_entry_id, amount)


def stale_pointer(monkeypatch: pytest.MonkeyPatch, transaction_id: str, journal_entry_id: str) -> None:
  """The transactions read answers `transaction_id` with a leftover proposal pointer (a multi-row bulk_book never
  cleared it); the schema forbids storing one on a linked row."""
  real_rows = items_module.db.rows

  async def rows(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
    found = await real_rows(session, sql, params)
    if sql.startswith(f"SELECT {bank.ITEMS_COLUMNS} FROM transactions"):
      for row in found:
        if row["id"] == transaction_id:
          row.update(potential_journal_entry_id=journal_entry_id, potential_match_method="auto_fuzzy", potential_match_confidence=None)
    return found

  monkeypatch.setattr(items_module.db, "rows", rows)
