"""Port of tests/pg/release-bank-rows-on-entry-delete.pg.test.ts (20): 20260920191000_release_bank_rows_on_entry_delete
(refs #2057), kept in SQL as the release_bank_row_when_verifikat_deleted triggers on transactions and
transaction_voucher_links.

The invariant: a bank row whose LAST booking anchor disappears because its verifikat is DELETED must stop claiming to
be handled ("Att bokföra" is is_business IS NULL AND is_ignored = false). The fix lives on the delete event, so it
holds for every door: the raw delete under the gnubok.allow_delete escape hatch (here `sanctioned()`, which sets it
for the block as SET LOCAL did), reset_fiscal_year (api.bookkeeping.fiscal_year_reset_rpc, called on the trusted
server path as the TS called it as the service role) and delete_last_voucher (api.bookkeeping.journal_rpc, called as
the owner). release_reversed_entry_transactions is api.transactions.service's port.

Accounted committed each fixture and delete on its own connection; here everything runs in the test's transaction,
which the triggers do not distinguish (they fire per statement on the final state). undo_sie_import and
replace_sie_import are deliberately not exercised, as in the TS.
"""

import time
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fiscal_year_reset_rpc import reset_fiscal_year
from api.bookkeeping.journal_rpc import delete_last_voucher
from api.common.db import sanctioned
from api.tests.banking.pg_world import as_service, as_user, rows, scalar, subset
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry, insert_transaction, seed_company
from api.transactions.service import release_reversed_entry_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RELEASED = {"is_business": None, "category": None, "reconciliation_method": None, "journal_entry_id": None}
# These bank sources are outgoing; their voucher uses the same bank side, so the anchor is otherwise valid.
OUTGOING = [Line("1930", debit_amount=0, credit_amount=100), Line("2999", debit_amount=100, credit_amount=0)]


async def posted(session: AsyncSession, s: Seeded, voucher_number: int = 0) -> UUID:
  return await insert_posted_journal_entry(session, s, voucher_number=voucher_number, lines=OUTGOING)


async def tx_state(session: AsyncSession, transaction_id: UUID) -> dict[str, Any]:
  found = await rows(
    session, "SELECT is_business, category, reconciliation_method, is_ignored, journal_entry_id FROM public.transactions WHERE id = :id", id=transaction_id
  )
  return found[0]


async def insert_handled_tx(
  session: AsyncSession,
  s: Seeded,
  *,
  journal_entry_id: UUID | None = None,
  is_business: bool = True,
  method: str | None = "auto_exact",
  category: str = "expense_office",
) -> UUID:
  """A bank row in the state every booking flow leaves it in."""
  tx = await insert_transaction(session, s.company_id, s.user_id)
  await session.execute(
    text("UPDATE public.transactions SET journal_entry_id = :je, is_business = :b, category = :cat, reconciliation_method = :m WHERE id = :id"),
    {"id": tx, "je": journal_entry_id, "b": is_business, "cat": category, "m": method},
  )
  return tx


async def insert_voucher_link(
  session: AsyncSession, s: Seeded, transaction_id: UUID, journal_entry_id: UUID, amount: int = -100, role: str = "bank_line"
) -> None:
  await session.execute(
    text("""INSERT INTO public.transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
            VALUES (:u, :c, :t, :je, :a, :r)"""),
    {"u": s.user_id, "c": s.company_id, "t": transaction_id, "je": journal_entry_id, "a": amount, "r": role},
  )


async def hard_delete_entries(session: AsyncSession, entry_ids: list[UUID]) -> None:
  """The mechanism every deletion door shares: the BFL escape hatch, then DELETE."""
  async with sanctioned(session, "gnubok.allow_delete"):
    await session.execute(text("DELETE FROM public.journal_entries WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": [str(i) for i in entry_ids]})


class TestADeletedVerifikatReleasesTheBankRowsItAnchored:
  async def test_pointer_anchor_the_row_returns_to_att_bokfora_whole(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s)
    tx = await insert_handled_tx(session, s, journal_entry_id=entry)

    await hard_delete_entries(session, [entry])

    assert subset(await tx_state(session, tx), RELEASED)
    # The canonical worklist predicate sees it again.
    assert (
      await scalar(
        session, "SELECT count(*)::int FROM public.transactions WHERE company_id = :c AND is_business IS NULL AND is_ignored = false", c=s.company_id
      )
      == 1
    )
    # And the repair RPC's predicate no longer finds a stranded row.
    stranded = await rows(
      session,
      """SELECT 1 FROM public.transactions t
          WHERE t.company_id = :c AND t.is_business = true AND t.is_ignored = false
            AND t.journal_entry_id IS NULL AND NOT public.is_transaction_booked(t.id)""",
      c=s.company_id,
    )
    assert len(stranded) == 0

  async def test_junction_only_anchor_samlingsverifikat_every_row_is_released(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s)
    a = await insert_handled_tx(session, s, method="manual")
    b = await insert_handled_tx(session, s, method="manual")
    await insert_voucher_link(session, s, a, entry)
    await insert_voucher_link(session, s, b, entry)

    await hard_delete_entries(session, [entry])

    assert subset(await tx_state(session, a), RELEASED)
    assert subset(await tx_state(session, b), RELEASED)

  async def test_bulk_book_n_1_pointer_and_a_link_to_the_same_verifikat_released(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s)
    tx = await insert_handled_tx(session, s, journal_entry_id=entry)
    await insert_voucher_link(session, s, tx, entry)

    await hard_delete_entries(session, [entry])

    assert subset(await tx_state(session, tx), RELEASED)

  async def test_a_row_split_over_two_verifikat_is_released_only_when_the_last_one_goes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await posted(session, s, 1)
    second = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, method="manual")
    await insert_voucher_link(session, s, tx, first, -60)
    await insert_voucher_link(session, s, tx, second, -40)

    await hard_delete_entries(session, [first])
    assert subset(await tx_state(session, tx), {"is_business": True, "category": "expense_office"})

    await hard_delete_entries(session, [second])
    assert subset(await tx_state(session, tx), RELEASED)

  async def test_both_verifikat_of_a_split_deleted_in_one_statement_released(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await posted(session, s, 1)
    second = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, method="manual")
    await insert_voucher_link(session, s, tx, first, -60)
    await insert_voucher_link(session, s, tx, second, -40)

    await hard_delete_entries(session, [first, second])

    assert subset(await tx_state(session, tx), RELEASED)


class TestARowThatIsStillAnchoredOrWasNeverTheLieIsLeftAlone:
  async def test_pointer_deleted_while_a_link_to_another_verifikat_remains_not_released(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    main = await posted(session, s, 1)
    residual = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=main)
    await insert_voucher_link(session, s, tx, residual)

    await hard_delete_entries(session, [main])

    assert subset(await tx_state(session, tx), {"journal_entry_id": None, "is_business": True, "category": "expense_office"})

  async def test_pointer_deleted_with_only_a_supplementary_link_left_released_it_books_no_bank_amount(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    main = await posted(session, s, 1)
    residual = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=main)
    await insert_voucher_link(session, s, tx, residual, role="other")

    await hard_delete_entries(session, [main])

    # Mirrors public.bank_row_anchors: only a bank_line link anchors a row.
    assert subset(await tx_state(session, tx), RELEASED)

  async def test_a_link_deleted_while_the_pointer_names_another_verifikat_not_released(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    main = await posted(session, s, 1)
    residual = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=main)
    await insert_voucher_link(session, s, tx, residual, role="other")

    await hard_delete_entries(session, [residual])

    assert subset(await tx_state(session, tx), {"journal_entry_id": main, "is_business": True})

  async def test_a_payment_row_that_lost_its_verifikat_holds_nothing_released_and_the_payment_register_keeps_its_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s)
    tx = await insert_handled_tx(session, s, journal_entry_id=entry)
    customer_id, invoice_id = uuid4(), uuid4()
    await session.execute(
      text("INSERT INTO public.customers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Kund')"), {"id": customer_id, "u": s.user_id, "c": s.company_id}
    )
    await session.execute(
      text("""INSERT INTO public.invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, total)
              VALUES (:id, :u, :c, :cu, 'F-1', '2026-06-01', '2026-06-30', 'paid', 100)"""),
      {"id": invoice_id, "u": s.user_id, "c": s.company_id, "cu": customer_id},
    )
    await session.execute(
      text("""INSERT INTO public.invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id, transaction_id)
              VALUES (:u, :c, :i, '2026-06-01', 100, :je, :t)"""),
      {"u": s.user_id, "c": s.company_id, "i": invoice_id, "je": entry, "t": tx},
    )

    await hard_delete_entries(session, [entry])

    # The FK nulls the payment row's verifikat, so it names no verifikat at all and the bank row's money is on no ledger:
    # every reader answers open, as public.bank_row_anchors does. The invoice's fate stays the payment register's job:
    # its row is not touched.
    assert subset(await tx_state(session, tx), RELEASED)
    assert await scalar(session, "SELECT public.is_transaction_booked(:t)", t=tx) is False
    payments = await rows(session, "SELECT journal_entry_id, transaction_id FROM public.invoice_payments WHERE invoice_id = :i", i=invoice_id)
    assert [(p["journal_entry_id"], p["transaction_id"]) for p in payments] == [(None, tx)]

  async def test_a_private_row_is_business_false_is_never_touched(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s)
    tx = await insert_handled_tx(session, s, journal_entry_id=entry, is_business=False, category="private", method=None)

    await hard_delete_entries(session, [entry])

    assert subset(await tx_state(session, tx), {"journal_entry_id": None, "is_business": False, "category": "private"})

  async def test_is_ignored_is_never_written(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s)
    tx = await insert_handled_tx(session, s, journal_entry_id=entry)

    await hard_delete_entries(session, [entry])

    assert (await tx_state(session, tx))["is_ignored"] is False

  async def test_another_company_is_out_of_reach_even_with_a_colliding_link(self, session: AsyncSession) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    entry = await posted(session, mine)
    their_entry = await posted(session, theirs)
    their_tx = await insert_handled_tx(session, theirs, journal_entry_id=their_entry)

    await hard_delete_entries(session, [entry])

    assert subset(await tx_state(session, their_tx), {"journal_entry_id": their_entry, "is_business": True})


class TestEveryLiveDeletionDoorReleasesItsBankRows:
  async def test_reset_fiscal_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s, 1)
    pointer = await insert_handled_tx(session, s, journal_entry_id=entry)
    via_link = await insert_handled_tx(session, s, method="manual")
    await insert_voucher_link(session, s, via_link, entry)

    await as_service(session)
    result = await reset_fiscal_year(session, s.company_id, s.fiscal_period_id, "2026", s.user_id)
    assert result["ok"] is True

    assert subset(await tx_state(session, pointer), RELEASED)
    assert subset(await tx_state(session, via_link), RELEASED)

  async def test_reset_fiscal_year_with_a_main_verifikat_and_its_residual_verifikat_in_the_same_year(self, session: AsyncSession) -> None:
    # The whole year goes in ONE statement. A per-row BEFORE DELETE rule would see the residual link while deleting the
    # main verifikat, and the pointer while deleting the residual, release on neither, and strand the row once both
    # referential actions had run. Judging the final state is what makes this pass.
    s = await seed_company(session)
    main = await posted(session, s, 1)
    residual = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=main)
    await insert_voucher_link(session, s, tx, residual, role="other")

    await as_service(session)
    result = await reset_fiscal_year(session, s.company_id, s.fiscal_period_id, "2026", s.user_id)
    assert result["ok"] is True

    assert subset(await tx_state(session, tx), RELEASED)

  async def test_delete_last_voucher_called_by_an_owner_session(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await posted(session, s, 1)
    tx = await insert_handled_tx(session, s, journal_entry_id=entry)

    await as_user(session, s.user_id, s.company_id)
    await delete_last_voucher(session, s.company_id, entry)

    assert subset(await tx_state(session, tx), RELEASED)


class TestWhatIsNotDeletionIsNotFought:
  async def test_storno_release_same_end_state_supplementary_link_dropped_no_error(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    main = await posted(session, s, 1)
    residual = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=main)
    await insert_voucher_link(session, s, tx, residual, role="other")

    assert await release_reversed_entry_transactions(session, s.company_id, main) == {"released": 1, "dropped": 1}
    assert subset(await tx_state(session, tx), RELEASED)

  async def test_correction_relink_pointer_swapped_a_to_b_in_one_write_stays_handled(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    original = await posted(session, s, 1)
    correction = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=original)

    await session.execute(
      text("UPDATE public.transactions SET journal_entry_id = :b WHERE company_id = :c AND journal_entry_id = :a"),
      {"a": original, "b": correction, "c": s.company_id},
    )

    assert subset(
      await tx_state(session, tx),
      {"journal_entry_id": correction, "is_business": True, "category": "expense_office", "reconciliation_method": "auto_exact"},
    )

  async def test_a_link_removed_by_an_application_write_its_verifikat_still_there_untouched(self, session: AsyncSession) -> None:
    # The split's rollback and koppla-bort delete junction rows and own the row's state themselves. The verifikat still
    # exists, so this is not the deletion class and the trigger's write must not fire.
    s = await seed_company(session)
    entry = await posted(session, s)
    tx = await insert_handled_tx(session, s, method="manual")
    await insert_voucher_link(session, s, tx, entry)

    await session.execute(text("DELETE FROM public.transaction_voucher_links WHERE company_id = :c AND transaction_id = :t"), {"c": s.company_id, "t": tx})

    assert subset(await tx_state(session, tx), {"is_business": True, "category": "expense_office", "reconciliation_method": "manual"})

  async def test_the_1_n_split_lock_write_keeps_is_business_true_until_its_links_land(self, session: AsyncSession) -> None:
    # linkTransactionToVouchers writes pointer NULL together with is_business = true and inserts the junction rows in a
    # LATER request. A trigger on transactions keyed on "pointer went NULL, no anchor left" would reset this row mid
    # split; this test guards against moving the invariant there.
    s = await seed_company(session)
    previous = await posted(session, s, 1)
    slice_a = await posted(session, s, 2)
    tx = await insert_handled_tx(session, s, journal_entry_id=previous, method="manual")

    # Request 1: the lock write.
    await session.execute(
      text("""UPDATE public.transactions SET journal_entry_id = NULL, reconciliation_method = 'manual', is_business = true
               WHERE id = :id AND journal_entry_id = :je"""),
      {"id": tx, "je": previous},
    )
    assert subset(await tx_state(session, tx), {"journal_entry_id": None, "is_business": True})

    # Request 2: the junction rows land.
    await insert_voucher_link(session, s, tx, slice_a)
    assert subset(await tx_state(session, tx), {"is_business": True, "category": "expense_office"})


class TestBulkDeletionStaysCheap:
  async def test_1000_verifikat_anchoring_2000_bank_rows_one_statement_all_released_no_runaway_cost(self, session: AsyncSession) -> None:
    # Every teardown and the year reset delete verifikat in bulk. The ceiling is deliberately loose: it exists to catch
    # a sequential scan or an O(n^2) slip (minutes), not to benchmark.
    s = await seed_company(session)
    n = 1000
    params = {"u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "n": n}
    await session.execute(text("CREATE TEMP TABLE bulk_e (id uuid, g int) ON COMMIT DROP"))
    await session.execute(text("INSERT INTO bulk_e SELECT gen_random_uuid(), g FROM generate_series(1, CAST(:n AS int)) g"), params)
    await session.execute(
      text("""INSERT INTO public.journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                              source_type, status)
              SELECT id, :u, :c, :fp, g, 'A', '2026-06-01', 'bulk', 'manual', 'draft' FROM bulk_e"""),
      params,
    )
    await session.execute(
      text("""INSERT INTO public.journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, sort_order)
              SELECT id, '1930', 100, 0, 'SEK', 0 FROM bulk_e
              UNION ALL
              SELECT id, '3001', 0, 100, 'SEK', 1 FROM bulk_e""")
    )
    await session.execute(text("UPDATE public.journal_entries SET status = 'posted' WHERE company_id = :c"), params)
    # N rows anchored by the pointer.
    await session.execute(
      text("""INSERT INTO public.transactions (company_id, user_id, currency, amount, date, description, journal_entry_id, is_business, category,
                                           reconciliation_method)
              SELECT :c, :u, 'SEK', 100, '2026-06-01', 'bulk ptr', id, true, 'income_services', 'auto_exact' FROM bulk_e"""),
      params,
    )
    # N rows anchored by the junction alone.
    await session.execute(
      text("""WITH t AS (
                INSERT INTO public.transactions (company_id, user_id, currency, amount, date, description, is_business, category, reconciliation_method)
                SELECT :c, :u, 'SEK', 100, '2026-06-01', 'bulk link ' || g, true, 'income_services', 'manual' FROM bulk_e
                RETURNING id, description
              )
              INSERT INTO public.transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
              SELECT :u, :c, t.id, e.id, 100, 'bank_line' FROM t JOIN bulk_e e ON t.description = 'bulk link ' || e.g"""),
      params,
    )

    started = time.monotonic()
    async with sanctioned(session, "gnubok.allow_delete"):
      await session.execute(text("DELETE FROM public.journal_entries WHERE company_id = :c"), params)
    elapsed = time.monotonic() - started

    counts = (
      await rows(
        session,
        """SELECT count(*) FILTER (WHERE is_business IS NULL AND category IS NULL AND reconciliation_method IS NULL
                                    AND journal_entry_id IS NULL)::int AS released,
                  count(*) FILTER (WHERE is_business = true)::int AS stranded
             FROM public.transactions WHERE company_id = :c""",
        c=s.company_id,
      )
    )[0]
    assert counts == {"released": 2 * n, "stranded": 0}
    assert elapsed < 60
