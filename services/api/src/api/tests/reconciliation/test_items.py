"""src/lib/reconciliation/__tests__/items.test.ts against api.reconciliation.items.

The cash account, its transactions, the junction anchors and the verifikat are real rows. What the TS mocked as other
functions stays replaced here: the skattekonto status, the unlinked-ledger RPC read (its lines as the TS listed them)
and the covering-set search (invoicing's detector is still a stub). alignLinkedTransactionsToWindow runs for real (the
TS's pass-through mock is what it does without a window); the window case spies on it and lets it pull the row in from
the database.

One TS fixture is a state the schema forbids: a linked row still carrying a proposal pointer
(transactions_potential_je_check requires journal_entry_id IS NULL). That pointer is added to the transactions read's
answer for that one row (see `stale_pointer`)."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation import items as items_module
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.items import list_account_items
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import L, cash_account, entry, junction, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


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


def gl_line(line_id: str, entry_id: str, credit: int, entry_date: str, number: int, description: str) -> dict[str, Any]:
  return {
    "line_id": line_id,
    "journal_entry_id": entry_id,
    "debit_amount": 0,
    "credit_amount": credit,
    "line_description": None,
    "entry_date": entry_date,
    "voucher_number": number,
    "voucher_series": "A",
    "entry_description": description,
    "source_type": "manual",
  }


class Mocks:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.monkeypatch = monkeypatch
    self.unlinked = Recorder([])
    self.covering = Recorder({})
    self.skv = Recorder(None)
    monkeypatch.setattr(bank, "fetch_unlinked_gl_lines", self.unlinked)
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

  async def test_buckets_bank_transactions_by_ignored_linked_proposed_open_and_nets_unlinked_ledger_lines_per_entry(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    cash = await bank_account(session, tenant)
    e1 = await entry(session, tenant, 1, (L("1930", credit_amount=31200), L("7010", debit_amount=31200)), on=date(2026, 8, 3))
    e2 = await entry(session, tenant, 2, (L("1930", debit_amount=2400), L("3001", credit_amount=2400)), on=date(2026, 8, 2))
    e_junc_a = await entry(session, tenant, 3, (L("1930", credit_amount=300), L("5010", debit_amount=300)), on=date(2026, 7, 31))
    e_junc_b = await entry(session, tenant, 4, (L("1930", credit_amount=200), L("5010", debit_amount=200)), on=date(2026, 7, 31))
    t_ign = await transaction(session, tenant, -10, date(2026, 8, 4), description="Dubblett", is_ignored=True, cash_account_id=cash)
    t_link = await transaction(session, tenant, -31200, date(2026, 8, 3), description="Lön", journal_entry_id=e1, cash_account_id=cash)
    t_prop = await transaction(session, tenant, 2400, date(2026, 8, 2), description="Swish", merchant_name="Swish 123", cash_account_id=cash)
    await propose(session, t_prop, e2, "auto_fuzzy", "0.82")
    t_open = await transaction(session, tenant, -1046, date(2026, 8, 1), description="Elgiganten", cash_account_id=cash)
    # Anchored only through transaction_voucher_links (bulk-book / residual): matched, pointer NULL.
    t_junc = await transaction(session, tenant, -500, date(2026, 7, 31), description="Samlingsverifikat", cash_account_id=cash)
    await junction(session, tenant, t_junc, e_junc_a, -300)
    await junction(session, tenant, t_junc, e_junc_b, -200, role="other")
    mocks.unlinked.result = [gl_line("l1", "e-3", 600, "2026-08-18", 231, "Elgiganten"), gl_line("l2", "e-3", 400, "2026-08-18", 231, "Elgiganten")]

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
    ledger = items["e-3"]
    assert (ledger["bucket"], ledger["side"], ledger["amount"], ledger["voucher_number"]) == ("unmatched_ledger", "ledger", -1000, 231)
    # Work order: proposed, unmatched external, unmatched ledger, ignored, upcoming, matched.
    assert result is not None
    assert [i["bucket"] for i in result["items"]] == ["proposed", "unmatched_external", "unmatched_ledger", "ignored", "matched", "matched"]
    assert result["total_count"] == 6
    # Only the rows nothing explains yet are searched for a covering set.
    assert len(mocks.covering.calls) == 1
    (_, _, account, rows), _ = mocks.covering.calls[0]
    assert (account["ledger_account"], account["currency"]) == ("1930", "SEK")
    assert [r["id"] for r in rows] == [str(t_open)]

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
    mocks.unlinked.result = [gl_line("l1", str(e2), 1250, "2026-08-03", 12, "Kontorsvaror")]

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
    set_proposal = {
      "journal_entry_id": "e-57",
      "voucher_number": 57,
      "voucher_series": "A",
      "entry_date": "2026-07-31",
      "description": "Inbetalning 063 + Inbetalning 064",
      "entry_status": "posted",
      "confidence": 0.95,
      "reasons": ["exact_sum_same_date"],
      "vouchers": [
        {
          "journal_entry_id": "e-57",
          "voucher_number": 57,
          "voucher_series": "A",
          "entry_date": "2026-07-31",
          "description": "Inbetalning 063",
          "amount": 62500,
        },
        {
          "journal_entry_id": "e-58",
          "voucher_number": 58,
          "voucher_series": "A",
          "entry_date": "2026-07-31",
          "description": "Inbetalning 064",
          "amount": 25750,
        },
      ],
    }
    mocks.covering.result = {str(t_bg): set_proposal}

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", limit=50)
    items = by_id(result)

    assert (items[str(t_bg)]["bucket"], items[str(t_bg)]["proposal"], items[str(t_bg)]["actions"]) == ("proposed", set_proposal, ["match", "book", "ignore"])
    assert (items[str(t_lonely)]["bucket"], items[str(t_lonely)]["proposal"]) == ("unmatched_external", None)
    assert result is not None
    assert [i["item_id"] for i in result["items"]] == [str(t_bg), str(t_lonely)]
    # A set proposal already carries its verifikat: no extra read for it.
    assert mocks.entry_reads == []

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

  async def test_lists_a_linked_row_in_the_window_of_its_verifikat_like_the_status_counts_it(
    self, session: AsyncSession, tenant: Seeded, mocks: Mocks, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    cash = await bank_account(session, tenant)
    e_a = await entry(session, tenant, 1, (L("1930", credit_amount=5000), L("5010", debit_amount=5000)), on=date(2026, 8, 5))
    e_6 = await entry(session, tenant, 6, (L("1930", debit_amount=25000), L("2081", credit_amount=25000)), on=date(2026, 8, 1))
    t_in = await transaction(session, tenant, -5000, date(2026, 8, 5), description="Insättning", journal_entry_id=e_a, cash_account_id=cash)
    t_pre = await transaction(session, tenant, 25000, date(2026, 7, 17), description="Insättning", journal_entry_id=e_6, cash_account_id=cash)
    align_calls: list[dict[str, Any]] = []
    real_align = bank.align_linked_transactions_to_window

    async def align(session: AsyncSession, **kwargs: Any) -> Any:
      align_calls.append(kwargs)
      return await real_align(session, **kwargs)

    monkeypatch.setattr(bank, "align_linked_transactions_to_window", align)

    res = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="matched", window_from="2026-07-30", window_to="2027-06-30")

    assert len(align_calls) == 1
    assert {k: align_calls[0][k] for k in ("bank_account", "from_", "to", "read_from", "read_to", "cash_account_id", "include_unassigned")} == {
      "bank_account": "1930",
      "from_": "2026-07-30",
      "to": "2027-06-30",
      "read_from": "2026-07-30",
      "read_to": "2027-06-30",
      "cash_account_id": str(cash),
      "include_unassigned": True,
    }
    assert res is not None
    assert [i["item_id"] for i in res["items"]] == [str(t_in), str(t_pre)]
    assert (res["items"][1]["bucket"], res["items"][1]["linked_journal_entry_id"]) == ("matched", str(e_6))

  async def test_returns_none_for_an_unknown_cash_account(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await cash_account(session, (await seed_company(session)).company_id, "1930", account_id=(unknown := uuid4()))
    # Another company's account is unknown to this one, as is a random id.
    assert await list_account_items(session, tenant.company_id, f"bank:{unknown}") is None
    assert await list_account_items(session, tenant.company_id, f"bank:{uuid4()}") is None

  async def test_nets_an_unlinked_ledger_line_as_the_ts_doubles_do(self, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    # Not in items.test.ts: pins items.ts' roundOre(Number(debit) - Number(credit)). The columns are unbounded
    # numeric; 637.88 - 612.845 is 25.034999999999968 in doubles (25.03), where the exact 25.035 rounds to 25.04.
    cash = await bank_account(session, tenant)
    line = {**gl_line("l1", "e-9", 0, "2026-08-18", 9, "Delbetalning"), "debit_amount": Decimal("637.88"), "credit_amount": Decimal("612.845")}
    mocks.unlinked.result = [line, {**gl_line("l2", "e-9", 0, "2026-08-18", 9, "Delbetalning"), "debit_amount": Decimal("0.004")}]

    result = await list_account_items(session, tenant.company_id, f"bank:{cash}", bucket="unmatched_ledger")

    assert by_id(result)["e-9"]["amount"] == Decimal("25.03")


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
