"""Port of tests/pg/match-batch-allocate-booked-ore.pg.test.ts (#119, migration 20261119090000): match_batch_allocate on a
SEK customer invoice whose issue verifikat already booked the öresavrundning, 1510 at the rounded "Att betala" and the
öre on 3740 (an issuance edited by hand).

The batch door credited 1510 with the whole remainder and booked the öre on 3740 again: total 12 500.25 issued
Dr 1510 12 500 / Dr 3740 0.25, settled by 12 500 as Cr 1510 12 500.25 / Dr 3740 0.25, so 1510 ended at -0.25 and 3740
carried the rounding twice. Now it clears what 1510 carries, and the staged preview shows the lines the RPC posts.

Accounted compared preview and posting inside every settlement. Here the postings run in the cases of the same name, and
the preview of every settlement in TestTheStagedPreviewShowsThePostedLines: invoicing's build_batch_allocation_preview
reads carried_sek only at the pin, so the settlements that need it are behind_pin.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.ore_rounding import ore_settlement_residual
from api.documents.carried_sek import document_carried_sek
from api.invoices.service import build_batch_allocation_preview
from api.reconciliation.service import match_batch_allocate
from api.tests.fixtures.pg import Line, Seeded, as_user, commit_checks, insert_posted_journal_entry, scalar
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import (
  fetch_lines,
  insert_bank_transaction,
  insert_customer,
  insert_customer_invoice,
  line_shapes,
  one,
  seed_tenant,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]

D = Decimal

carried_at_pin = behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "the preview reads carried_sek")


@dataclass(frozen=True, slots=True)
class Issued:
  invoice_id: UUID
  issue_id: UUID


async def issued_invoice(session: AsyncSession, s: Seeded, total: Decimal, lines: list[Line]) -> Issued:
  """A sent SEK invoice of `total` whose issue verifikat posts `lines`."""
  voucher_number = await scalar(session, "SELECT count(*) + 1 FROM journal_entries WHERE company_id = :c AND voucher_series = 'K'", c=s.company_id)
  issue_id = await insert_posted_journal_entry(
    session, s, voucher_series="K", voucher_number=voucher_number, entry_date=date(2026, 6, 1), source_type="invoice_created", lines=lines
  )
  invoice_id = await insert_customer_invoice(session, s, await insert_customer(session, s), total)
  await session.execute(text("UPDATE invoices SET journal_entry_id = :je WHERE id = :id"), {"je": issue_id, "id": invoice_id})
  return Issued(invoice_id, issue_id)


async def rounded_down(session: AsyncSession, s: Seeded) -> Issued:
  """12 500.25 issued with 1510 at 12 500 and the 0.25 debited to 3740."""
  lines = [Line("1510", debit_amount=12500), Line("3740", debit_amount=D("0.25")), Line("3001", credit_amount=D("12500.25"))]
  return await issued_invoice(session, s, D("12500.25"), lines)


async def rounded_up(session: AsyncSession, s: Seeded) -> Issued:
  """4 999.75 issued with 1510 at 5 000 and the 0.25 credited to 3740."""
  lines = [Line("1510", debit_amount=5000), Line("3740", credit_amount=D("0.25")), Line("3001", credit_amount=D("4999.75"))]
  return await issued_invoice(session, s, D("4999.75"), lines)


async def plain(session: AsyncSession, s: Seeded) -> Issued:
  """1 000.40 issued with 1510 at the total: the öre are the settlement's."""
  return await issued_invoice(session, s, D("1000.4"), [Line("1510", debit_amount=D("1000.4")), Line("3001", credit_amount=D("1000.4"))])


type Issue = Callable[[AsyncSession, Seeded], Awaitable[Issued]]


def allocation(invoice_id: UUID, amount: Decimal | int | str) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": D(amount)}


async def settle(session: AsyncSession, s: Seeded, *allocations: dict[str, Any]) -> tuple[UUID, list[str]]:
  """One bank row of the allocations' sum booked on them: the verifikat and its lines."""
  tx_id = await insert_bank_transaction(session, s, sum(a["amount"] for a in allocations), date="2026-06-05")
  async with as_user(session, s.user_id, s.company_id):
    result = await match_batch_allocate(session, tx_id, list(allocations), s.company_id)
  assert result["ok"] is True
  await commit_checks(session)
  return UUID(result["journal_entry_id"]), line_shapes(await fetch_lines(session, result["journal_entry_id"]))


async def balance(session: AsyncSession, entry_ids: list[UUID], account: str) -> Decimal:
  """Debit less credit on `account` over the given verifikat."""
  return D(
    await scalar(
      session,
      """SELECT COALESCE(SUM(debit_amount - credit_amount), 0) FROM journal_entry_lines
          WHERE journal_entry_id = ANY(:ids) AND account_number = :account""",
      ids=entry_ids,
      account=account,
    )
  )


async def invoice_state(session: AsyncSession, invoice_id: UUID) -> tuple[str, Decimal, Decimal]:
  row = await one(session, "SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :id", id=invoice_id)
  return row["status"], row["paid_amount"], row["remaining_amount"]


class TestAnInvoiceWhoseIssueVerifikatBookedTheOresavrundning:
  async def test_rounded_down_settled_at_the_rounded_amount_1510_ends_at_0_and_3740_keeps_one_rounding(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await rounded_down(session, s)

    entry_id, posted = await settle(session, s, allocation(issued.invoice_id, 12500))

    assert posted == ["1510 D0 K12500", "1930 D12500 K0"]
    assert await balance(session, [issued.issue_id, entry_id], "1510") == 0
    assert await balance(session, [issued.issue_id, entry_id], "3740") == D("0.25")
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("12500.25"), 0)
    payments = await session.execute(text("SELECT amount FROM invoice_payments WHERE invoice_id = :id"), {"id": issued.invoice_id})
    assert payments.scalars().all() == [D("12500.25")]

  async def test_rounded_up_settled_at_the_rounded_amount_1510_ends_at_0_and_3740_keeps_one_rounding(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await rounded_up(session, s)

    entry_id, posted = await settle(session, s, allocation(issued.invoice_id, 5000))

    assert posted == ["1510 D0 K5000", "1930 D5000 K0"]
    assert await balance(session, [issued.issue_id, entry_id], "1510") == 0
    assert await balance(session, [issued.issue_id, entry_id], "3740") == D("-0.25")
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("4999.75"), 0)

  async def test_settled_at_the_exact_total_1510_gives_up_what_it_carries_and_3740_takes_the_ore_back(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await rounded_down(session, s)

    entry_id, posted = await settle(session, s, allocation(issued.invoice_id, "12500.25"))

    assert posted == ["1510 D0 K12500", "3740 D0 K0.25", "1930 D12500.25 K0"]
    assert await balance(session, [issued.issue_id, entry_id], "1510") == 0
    assert await balance(session, [issued.issue_id, entry_id], "3740") == 0
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("12500.25"), 0)

  async def test_a_part_allocation_clears_its_own_kronor_and_the_rest_clears_what_1510_still_carries(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await rounded_down(session, s)

    part_id, part = await settle(session, s, allocation(issued.invoice_id, 5000))
    assert part == ["1510 D0 K5000", "1930 D5000 K0"]
    assert await invoice_state(session, issued.invoice_id) == ("partially_paid", 5000, D("7500.25"))

    rest_id, rest = await settle(session, s, allocation(issued.invoice_id, 7500))
    assert rest == ["1510 D0 K7500", "1930 D7500 K0"]
    assert await balance(session, [issued.issue_id, part_id, rest_id], "1510") == 0
    assert await balance(session, [issued.issue_id, part_id, rest_id], "3740") == D("0.25")
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("12500.25"), 0)


class TestAfterAPartPaymentThatLeavesWholeKronorOpen:
  """20261127121500."""

  async def test_rounded_down_the_last_7500_clears_the_7499_75_1510_carries_and_gives_the_issue_ore_back_on_3740(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await rounded_down(session, s)

    part_id, _ = await settle(session, s, allocation(issued.invoice_id, "5000.25"))
    assert await invoice_state(session, issued.invoice_id) == ("partially_paid", D("5000.25"), 7500)

    rest_id, rest = await settle(session, s, allocation(issued.invoice_id, 7500))
    # Before: Cr 1510 7 500, and -0,25 stayed on 1510 of a paid invoice.
    assert rest == ["1510 D0 K7499.75", "3740 D0 K0.25", "1930 D7500 K0"]
    entries = [issued.issue_id, part_id, rest_id]
    assert await balance(session, entries, "1510") == 0
    # The customer paid the exact total, so no rounding is left on 3740.
    assert await balance(session, entries, "3740") == 0
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("12500.25"), 0)

  async def test_rounded_up_the_last_3000_clears_the_3000_25_1510_carries(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await rounded_up(session, s)

    part_id, _ = await settle(session, s, allocation(issued.invoice_id, "1999.75"))
    assert await invoice_state(session, issued.invoice_id) == ("partially_paid", D("1999.75"), 3000)

    rest_id, rest = await settle(session, s, allocation(issued.invoice_id, 3000))
    assert rest == ["1510 D0 K3000.25", "3740 D0.25 K0", "1930 D3000 K0"]
    entries = [issued.issue_id, part_id, rest_id]
    assert await balance(session, entries, "1510") == 0
    assert await balance(session, entries, "3740") == 0
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("4999.75"), 0)

  async def test_an_invoice_whose_1510_carries_the_remainder_the_last_whole_kronor_clear_just_those(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await plain(session, s)

    part_id, _ = await settle(session, s, allocation(issued.invoice_id, "400.4"))
    rest_id, rest = await settle(session, s, allocation(issued.invoice_id, 600))

    assert rest == ["1510 D0 K600", "1930 D600 K0"]
    assert await balance(session, [issued.issue_id, part_id, rest_id], "1510") == 0
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("1000.4"), 0)


class TestAnInvoiceWhose1510CarriesTheWholeTotalUnchanged:
  async def test_settled_a_few_ore_short_cr_1510_the_remainder_dr_3740_the_ore(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    issued = await plain(session, s)

    entry_id, posted = await settle(session, s, allocation(issued.invoice_id, 1000))

    assert posted == ["1510 D0 K1000.4", "3740 D0.4 K0", "1930 D1000 K0"]
    assert await balance(session, [issued.issue_id, entry_id], "1510") == 0
    assert await invoice_state(session, issued.invoice_id) == ("paid", D("1000.4"), 0)

  async def test_in_one_samlingsverifikat_with_an_invoice_that_booked_its_ore_each_clears_what_its_1510_carries(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    booked = await rounded_down(session, s)
    normal = await plain(session, s)

    entry_id, posted = await settle(session, s, allocation(booked.invoice_id, 12500), allocation(normal.invoice_id, 1000))

    assert sorted(posted) == ["1510 D0 K1000.4", "1510 D0 K12500", "1930 D13500 K0", "3740 D0.4 K0"]
    entries = [booked.issue_id, normal.issue_id, entry_id]
    assert await balance(session, entries, "1510") == 0
    assert await balance(session, entries, "3740") == D("0.65")
    assert (await invoice_state(session, booked.invoice_id))[::2] == ("paid", 0)
    assert (await invoice_state(session, normal.invoice_id))[::2] == ("paid", 0)


async def carried_sek_of(session: AsyncSession, s: Seeded, invoice: dict[str, Any]) -> Decimal | None:
  """src/lib/bookkeeping/ledger-carried-sek.ts carriedSekOf (bookkeeping.api.15) for a kronor customer invoice: what 1510
  carries when the issue verifikat booked the öre, else None."""
  carried = await document_carried_sek(session, s.company_id, "customer", invoice["id"])
  return carried["sek"] if carried["ok"] and ore_settlement_residual(invoice["remaining_amount"], carried["sek"]) != 0 else None


async def preview(session: AsyncSession, s: Seeded, *allocations: dict[str, Any]) -> list[str]:
  """The staged preview, built as the dry run builds it: carriedSekOf on the real rows."""
  invoices = {}
  for a in allocations:
    invoice = await one(
      session,
      "SELECT id, currency, exchange_rate, remaining_amount, total, paid_amount, journal_entry_id FROM invoices WHERE id = CAST(:id AS uuid)",
      id=a["invoice_id"],
    )
    invoices[a["invoice_id"]] = {**invoice, "carried_sek": await carried_sek_of(session, s, invoice)}
  built = build_batch_allocation_preview(
    {
      "transaction": {"amount": sum(a["amount"] for a in allocations), "currency": "SEK", "date": "2026-06-05"},
      "bankAccount": "1930",
      "allocations": list(allocations),
      "invoices": invoices,
    }
  )
  assert built["balanced"] is True
  return line_shapes([{**line, "debit_amount": line["debit"], "credit_amount": line["credit"]} for line in built["lines"]])


class TestTheStagedPreviewShowsThePostedLines:
  @pytest.mark.parametrize(
    ("issue", "paid_before", "amount"),
    [
      pytest.param(rounded_down, None, "12500", marks=carried_at_pin, id="rounded_down"),
      pytest.param(rounded_up, None, "5000", marks=carried_at_pin, id="rounded_up"),
      pytest.param(rounded_down, None, "12500.25", marks=carried_at_pin, id="exact_total"),
      pytest.param(rounded_down, None, "5000", id="part"),
      pytest.param(rounded_down, "5000", "7500", marks=carried_at_pin, id="rest_after_part"),
      pytest.param(rounded_down, None, "5000.25", id="part_leaving_whole_kronor_down"),
      pytest.param(rounded_down, "5000.25", "7500", marks=carried_at_pin, id="whole_kronor_down"),
      pytest.param(rounded_up, None, "1999.75", id="part_leaving_whole_kronor_up"),
      pytest.param(rounded_up, "1999.75", "3000", marks=carried_at_pin, id="whole_kronor_up"),
      pytest.param(plain, None, "400.4", id="part_leaving_whole_kronor_plain"),
      pytest.param(plain, "400.4", "600", id="whole_kronor_plain"),
      pytest.param(plain, None, "1000", id="plain_short"),
    ],
  )
  async def test_one_invoice(self, session: AsyncSession, issue: Issue, paid_before: str | None, amount: str) -> None:
    s = await seed_tenant(session)
    issued = await issue(session, s)
    if paid_before is not None:
      await settle(session, s, allocation(issued.invoice_id, paid_before))
    shown = await preview(session, s, allocation(issued.invoice_id, amount))
    _, posted = await settle(session, s, allocation(issued.invoice_id, amount))
    assert sorted(shown) == sorted(posted)

  @carried_at_pin
  async def test_one_samlingsverifikat_over_a_booked_and_a_plain_invoice(self, session: AsyncSession) -> None:
    s = await seed_tenant(session)
    allocations = [allocation((await rounded_down(session, s)).invoice_id, 12500), allocation((await plain(session, s)).invoice_id, 1000)]
    shown = await preview(session, s, *allocations)
    _, posted = await settle(session, s, *allocations)
    assert sorted(shown) == sorted(posted)
