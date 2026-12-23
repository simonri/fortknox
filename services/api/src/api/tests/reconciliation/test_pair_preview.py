"""Port of src/lib/reconciliation/__tests__/pair-preview.test.ts (15 cases, crm#1147): what a staged reconciliation_match
tells the reviewer. The rows and verifikat the TS queued on its Supabase double are real rows; the read of the rows
already linked to a verifikat is skatteverket's stub, replaced by its query. Amounts are made up.
"""

from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db_error import DatabaseError
from api.reconciliation import db
from api.reconciliation.pair_preview import PAIR_PREVIEW_MAX_PAIRS, PAIR_PREVIEW_MAX_ROWS, describe_match_pairs
from api.skatteverket import service as skatteverket
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, failing_statements, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SEP_1, SEP_2, SEP_14, SEP_16 = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 14), date(2026, 9, 16)

NO_READ: Any = None
"""A session no read may touch."""

# Payment into the skattekonto and the debitering it paid, in one voucher: 1630 nets to 0.
PAYROLL_LINES = (L("1630", 12225), L("1630", 0, 12225), L("1930", 0, 12225), L("2710", 4521), L("2731", 7704))


async def skv_row(session: AsyncSession, s: Seeded, on: date, label: str, amount: float | int, *, linked_to: str | None = None) -> str:
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions
        (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
      VALUES (:id, :c, :k, :d, :t, :a, 'booked', :je)
    """),
    {"id": row_id, "c": s.company_id, "k": str(row_id), "d": on, "t": label, "a": Decimal(str(amount)), "je": linked_to and UUID(linked_to)},
  )
  return str(row_id)


async def voucher(session: AsyncSession, s: Seeded, number: int, on: date, description: str, lines: Sequence[L]) -> str:
  return str(await entry(session, s, number, lines, on=on, description=description))


async def payroll(session: AsyncSession, s: Seeded) -> str:
  return await voucher(session, s, 412, SEP_14, "Skattekonto september", PAYROLL_LINES)


@pytest.fixture(autouse=True)
def linked_reads(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
  """fetchRowsLinkedToEntries as its query; the verifikat ids each call asked for."""
  asked: list[list[str]] = []

  async def fetch(session: AsyncSession, company_id: UUID, journal_entry_ids: list[str]) -> list[dict[str, Any]]:
    asked.append(journal_entry_ids)
    return await db.rows(
      session,
      """
      SELECT id, journal_entry_id, belopp_skatteverket AS amount FROM skattekonto_transactions
       WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
      """,
      {"c": company_id, "ids": journal_entry_ids},
    )

  monkeypatch.setattr(skatteverket, "fetch_rows_linked_to_entries", fetch)
  return asked


async def describe(session: AsyncSession, s: Seeded, key: str, pairs: list[dict[str, Any]], **options: Any) -> Any:
  """The preview, which these cases expect to exist."""
  preview = await describe_match_pairs(session, s.company_id, key, pairs, **options)
  assert preview is not None
  return preview


class TestSkattekonto:
  async def test_states_the_rows_the_verifikat_and_what_it_holds_on_1630_for_an_n_to_1_pair(self, session: AsyncSession, tenant: Seeded) -> None:
    fee = await skv_row(session, tenant, SEP_16, "Arbetsgivaravgift augusti 2026", -7704)
    tax = await skv_row(session, tenant, SEP_14, "Avdragen skatt augusti 2026", -4521)
    je = await payroll(session, tenant)
    await skv_row(session, tenant, SEP_14, "Inbetalning", 12225, linked_to=je)
    pairs = [{"external_ids": [fee, tax], "journal_entry_ids": [je]}]

    assert await describe(session, tenant, "skattekonto", pairs, remainders={je: Decimal(0)}) == {
      "ledger_account": "1630",
      "pair_details_omitted": 0,
      "pair_details": [
        {
          # Oldest first, whatever order the pair names them in.
          "rows": [
            {"external_id": tax, "date": "2026-09-14", "text": "Avdragen skatt augusti 2026", "amount": -4521},
            {"external_id": fee, "date": "2026-09-16", "text": "Arbetsgivaravgift augusti 2026", "amount": -7704},
          ],
          "row_count": 2,
          "rows_total": -12225,
          "entries": [
            {
              "journal_entry_id": je,
              "voucher_series": "A",
              "voucher_number": 412,
              "entry_date": "2026-09-14",
              "description": "Skattekonto september",
              # Only the lines on 1630 count: 1930, 2710 and 2731 are other accounts.
              "account_debit": 12225,
              "account_credit": 12225,
            }
          ],
          "already_linked_count": 1,
          "already_linked_total": 12225,
          "remainder_amount": 0,
        }
      ],
    }

    # Every read is scoped to the company: another company can describe neither side.
    other = await seed_company(session)
    assert await describe_match_pairs(session, other.company_id, "skattekonto", pairs) is None
    theirs = await skv_row(session, other, SEP_14, "Avdragen skatt", -1)
    assert await describe_match_pairs(session, other.company_id, "skattekonto", [{"external_ids": [theirs], "journal_entry_ids": [je]}]) is None

  async def test_carries_the_dry_runs_remainder_and_says_nothing_about_it_when_the_dry_run_did_not(self, session: AsyncSession, tenant: Seeded) -> None:
    tax = await skv_row(session, tenant, SEP_14, "Avdragen skatt augusti 2026", -4521)
    je = await payroll(session, tenant)
    pairs = [{"external_ids": [tax], "journal_entry_ids": [je], "allow_remainder": True}]

    first = (await describe(session, tenant, "skattekonto", pairs, remainders={je: Decimal(4521)}))["pair_details"][0]
    assert (first["rows_total"], first["remainder_amount"]) == (-4521, 4521)
    assert "already_linked_count" not in first

    second = (await describe(session, tenant, "skattekonto", pairs))["pair_details"][0]
    assert "remainder_amount" not in second

  async def test_never_counts_a_row_of_the_staged_pairs_as_already_linked(self, session: AsyncSession, tenant: Seeded) -> None:
    je = await payroll(session, tenant)
    # Staged a second time after a first approval: the row now points at the verifikat.
    tax = await skv_row(session, tenant, SEP_14, "Avdragen skatt augusti 2026", -4521, linked_to=je)
    preview = await describe(session, tenant, "skattekonto", [{"external_ids": [tax], "journal_entry_ids": [je]}])
    assert "already_linked_count" not in preview["pair_details"][0]

  async def test_sums_to_the_ore(self, session: AsyncSession, tenant: Seeded) -> None:
    rows = [await skv_row(session, tenant, SEP_14, "Kostnadsränta", a) for a in (-0.1, -0.2)]
    je = await voucher(session, tenant, 7, SEP_14, "Ränta", [L("1630", 0, "0.1"), L("1630", 0, "0.2"), L("8423", "0.3")])
    pair = (await describe(session, tenant, "skattekonto", [{"external_ids": rows, "journal_entry_ids": [je]}]))["pair_details"][0]
    assert pair["rows_total"] == Decimal("-0.3")
    assert (pair["entries"][0]["account_debit"], pair["entries"][0]["account_credit"]) == (0, Decimal("0.3"))

  async def test_lists_at_most_20_rows_of_a_pair_with_the_count_and_the_sum_of_all_of_them(self, session: AsyncSession, tenant: Seeded) -> None:
    ids = [await skv_row(session, tenant, SEP_1 + timedelta(days=i), f"Rad {i + 1}", -100) for i in range(PAIR_PREVIEW_MAX_ROWS + 5)]
    je = await voucher(session, tenant, 9, date(2026, 9, 30), "Samlingsverifikat", bank_lines(-2500, "1630"))
    pair = (await describe(session, tenant, "skattekonto", [{"external_ids": ids, "journal_entry_ids": [je]}]))["pair_details"][0]
    assert len(pair["rows"]) == PAIR_PREVIEW_MAX_ROWS
    assert pair["rows"][0]["date"] == "2026-09-01"
    assert (pair["row_count"], pair["rows_total"]) == (25, -2500)

  async def test_describes_the_first_50_pairs_and_counts_the_rest(self, session: AsyncSession, tenant: Seeded, linked_reads: list[list[str]]) -> None:
    pairs = [
      {
        "external_ids": [await skv_row(session, tenant, SEP_14, "Kostnadsränta", -1)],
        "journal_entry_ids": [await voucher(session, tenant, i + 1, SEP_14, "Ränta", bank_lines(-1, "1630"))],
      }
      for i in range(PAIR_PREVIEW_MAX_PAIRS)
    ]
    # The pairs left out are not read either: these could not be described.
    left_out = [{"external_ids": [str(uuid4())], "journal_entry_ids": [str(uuid4())]} for _ in range(10)]
    preview = await describe(session, tenant, "skattekonto", pairs + left_out)
    assert (len(preview["pair_details"]), preview["pair_details_omitted"]) == (PAIR_PREVIEW_MAX_PAIRS, 10)
    assert [len(ids) for ids in linked_reads] == [PAIR_PREVIEW_MAX_PAIRS]


class TestBank:
  async def test_reads_the_accounts_own_ledger_account_and_states_no_remainder(
    self, session: AsyncSession, tenant: Seeded, linked_reads: list[list[str]]
  ) -> None:
    key = f"bank:{await cash_account(session, tenant.company_id, '1940')}"
    tx = str(await transaction(session, tenant, 500, SEP_2, description="Swish inbetalning"))
    # A row without a text of its own is named by its merchant.
    tx2 = str(await transaction(session, tenant, 250, SEP_1, description="", merchant_name="Kund AB"))
    je = await voucher(session, tenant, 31, SEP_2, "Dagskassa", [L("1940", 750), L("1930", 99), L("3001", 0, 849)])

    # The staging tool passes its remainder map for every account kind; a bank pair links row by row and has no
    # remainder to state.
    preview = await describe(session, tenant, key, [{"external_ids": [tx, tx2], "journal_entry_ids": [je]}], remainders={je: Decimal(0)})
    assert preview["ledger_account"] == "1940"
    assert preview["pair_details"][0] == {
      "rows": [
        {"external_id": tx2, "date": "2026-09-01", "text": "Kund AB", "amount": 250},
        {"external_id": tx, "date": "2026-09-02", "text": "Swish inbetalning", "amount": 500},
      ],
      "row_count": 2,
      "rows_total": 750,
      "entries": [
        {
          "journal_entry_id": je,
          "voucher_series": "A",
          "voucher_number": 31,
          "entry_date": "2026-09-02",
          "description": "Dagskassa",
          "account_debit": 750,
          "account_credit": 0,
        }
      ],
    }
    # No "already linked" read on a bank account: that is skattekonto's rule.
    assert linked_reads == []

  async def test_shows_the_slice_per_verifikat_for_one_row_split_over_several(self, session: AsyncSession, tenant: Seeded) -> None:
    key = f"bank:{await cash_account(session, tenant.company_id, '1930')}"
    tx = str(await transaction(session, tenant, -800, SEP_2, description="Leverantörsbetalning"))
    v1 = await voucher(session, tenant, 40, SEP_1, "Faktura 1", bank_lines(-500, other="2440"))
    v2 = await voucher(session, tenant, 41, SEP_1, "Faktura 2", bank_lines(-300, other="2440"))
    allocations = [{"journal_entry_id": v1, "amount": -500}, {"journal_entry_id": v2, "amount": -300}]
    preview = await describe(session, tenant, key, [{"external_ids": [tx], "journal_entry_ids": [v1, v2], "allocations": allocations}])
    entries = preview["pair_details"][0]["entries"]
    assert [(e["voucher_number"], e["allocated_amount"], e["account_credit"]) for e in entries] == [(40, -500, 500), (41, -300, 300)]

  async def test_names_another_currency_and_gives_no_sum_for_rows_in_several(self, session: AsyncSession, tenant: Seeded) -> None:
    key = f"bank:{await cash_account(session, tenant.company_id, '1932', currency='EUR')}"
    eur = str(await transaction(session, tenant, 100, SEP_2, currency="EUR", description="Payment"))
    sek = str(await transaction(session, tenant, 100, SEP_2, description="Betalning"))
    je = await voucher(session, tenant, 50, SEP_2, "EUR-betalning", bank_lines(1130, "1932"))

    one = (await describe(session, tenant, key, [{"external_ids": [eur], "journal_entry_ids": [je]}]))["pair_details"][0]
    assert [(r["external_id"], r["amount"], r["currency"]) for r in one["rows"]] == [(eur, 100, "EUR")]
    assert (one["rows_total"], one["rows_currency"]) == (100, "EUR")

    two = (await describe(session, tenant, key, [{"external_ids": [eur, sek], "journal_entry_ids": [je]}]))["pair_details"][0]
    assert two["rows_total"] is None
    assert "rows_currency" not in two


class TestNothingToDescribe:
  async def test_returns_none_for_an_account_without_outside_rows_and_makes_no_read(self) -> None:
    pair = [{"external_ids": [str(uuid4())], "journal_entry_ids": [str(uuid4())]}]
    assert await describe_match_pairs(NO_READ, uuid4(), "manual:2440", pair) is None
    assert await describe_match_pairs(NO_READ, uuid4(), "not-a-key", pair) is None

  async def test_returns_none_when_every_pair_is_verifikat_settled_against_each_other(self) -> None:
    pair = [{"external_ids": [], "journal_entry_ids": [str(uuid4()), str(uuid4())]}]
    assert await describe_match_pairs(NO_READ, uuid4(), f"bank:{uuid4()}", pair) is None

  async def test_returns_none_never_half_a_pair_when_a_row_or_a_verifikat_cannot_be_read(self, session: AsyncSession, tenant: Seeded) -> None:
    je = await payroll(session, tenant)
    tax = await skv_row(session, tenant, SEP_14, "Avdragen skatt augusti 2026", -4521)
    for external_ids, entry_ids in (([tax, str(uuid4())], [je]), ([tax], [str(uuid4())])):
      pair = [{"external_ids": external_ids, "journal_entry_ids": entry_ids}]
      assert await describe_match_pairs(session, tenant.company_id, "skattekonto", pair) is None

  async def test_returns_none_for_an_id_that_is_no_uuid_before_any_read_of_the_rows(
    self, session: AsyncSession, tenant: Seeded, linked_reads: list[list[str]]
  ) -> None:
    pair = [{"external_ids": ["row-1"], "journal_entry_ids": [str(uuid4())]}]
    assert await describe_match_pairs(session, tenant.company_id, "skattekonto", pair) is None
    assert linked_reads == []

  async def test_returns_none_when_the_bank_account_is_not_the_companys(self, session: AsyncSession, tenant: Seeded) -> None:
    other = await seed_company(session)
    key = f"bank:{await cash_account(session, other.company_id, '1930')}"
    tx = str(await transaction(session, tenant, 500, SEP_2))
    je = await voucher(session, tenant, 1, SEP_2, "Dagskassa", bank_lines(500))
    assert await describe_match_pairs(session, tenant.company_id, key, [{"external_ids": [tx], "journal_entry_ids": [je]}]) is None

  async def test_raises_on_a_failed_read_for_the_caller_to_stage_without_details(self, session: AsyncSession, tenant: Seeded) -> None:
    pair = [{"external_ids": [str(uuid4())], "journal_entry_ids": [str(uuid4())]}]
    async with failing_statements(session, "FROM skattekonto_transactions", "timeout", "57014"):
      with pytest.raises(DatabaseError, match="Kunde inte läsa raderna: timeout"):
        await describe_match_pairs(session, tenant.company_id, "skattekonto", pair)
    # The staging goes on in the same transaction.
    assert await scalar(session, "SELECT 1") == 1
