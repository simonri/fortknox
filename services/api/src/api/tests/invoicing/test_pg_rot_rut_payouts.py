"""Ports of two ROT/RUT payout suites of tests/pg (invoicing.tests.01) against the ported RPCs on the migrated database:

- rot-rut-apply-beslut-rpc.pg.test.ts (5): apply_rot_rut_beslut (api.invoices.rot_rut_beslut_import), run in a
  savepoint as its caller runs it, so a RAISE rolls the whole beslut back. The SECURITY INVOKER case runs the outsider
  and the member as the session's acting user (`withUserContext` is `as_user`); the RLS that hid another company's
  request is the function's own membership filter.
- rot-rut-link-payout-voucher.pg.test.ts (10): link_rot_rut_payout_voucher (api.invoices.rot_rut_link_voucher) and the
  release_rot_rut_settlement_on_reversal trigger. The verifikat is marked reversed with the status change the
  immutability trigger permits, as Accounted's fixture did (no storno is needed for what the trigger reads). The
  parallel-link case needs two transactions that really commit, so it runs on a scratch database of its own.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.rot_rut_beslut_import import _apply_rot_rut_beslut, _ApplyRefused
from api.invoices.rot_rut_link_voucher import link_rot_rut_payout_voucher
from api.money import js_round2
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company, insert_company_member, insert_posted_journal_entry, insert_user, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

pytestmark = pytest.mark.asyncio

SKV_REF = "20260000185-01"


async def insert_deduction_invoice(session: AsyncSession, user_id: UUID, company_id: UUID, deduction_total: Decimal | int, day: date) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund', 'individual')"),
    {"id": customer_id, "u": user_id, "c": company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_date, due_date, currency, vat_treatment, vat_rate, deduction_total)
      VALUES (:id, :u, :c, :cu, :d, :due, 'SEK', 'standard_25', 25, :t)
    """),
    {"id": invoice_id, "u": user_id, "c": company_id, "cu": customer_id, "d": day, "due": day.replace(day=30), "t": deduction_total},
  )
  return invoice_id


async def insert_item(session: AsyncSession, request_id: UUID, invoice_id: UUID, amount: Decimal | int) -> UUID:
  item_id = uuid4()
  await session.execute(
    text("INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount) VALUES (:id, :r, :i, :a)"),
    {"id": item_id, "r": request_id, "i": invoice_id, "a": amount},
  )
  return item_id


# ── rot-rut-apply-beslut-rpc.pg.test.ts ─────────────────────────────────────────────────────────────────────────


async def seed_request_with_items(session: AsyncSession, user_id: UUID, company_id: UUID, item_count: int = 2) -> tuple[UUID, list[UUID]]:
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
      VALUES (:id, :c, :u, 'rot', 'ROT 2026-07-02', 'submitted', 3000, 'rot_2026-07-02.xml')
    """),
    {"id": request_id, "c": company_id, "u": user_id},
  )
  items = []
  for _ in range(item_count):
    invoice_id = await insert_deduction_invoice(session, user_id, company_id, 3000, date(2026, 6, 1))
    items.append(await insert_item(session, request_id, invoice_id, 1500))
  return request_id, items


async def apply_beslut(session: AsyncSession, request_id: Any, items: Any, decided_total: int, status: str = "submitted") -> None:
  async with session.begin_nested():
    await _apply_rot_rut_beslut(session, str(request_id), items, decided_total, SKV_REF, status)


async def request_header(session: AsyncSession, request_id: UUID) -> Any:
  return (
    await session.execute(text("SELECT decided_total, decided_at, skv_referensnummer, status FROM rot_rut_payout_requests WHERE id = :id"), {"id": request_id})
  ).one()


async def archive(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :id"), {"id": company_id})


async def an_owner_company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  return user_id, await insert_company(session, user_id)


class TestApplyRotRutBeslut:
  async def test_applies_item_decided_amounts_and_the_request_header_in_one_call(self, session: AsyncSession) -> None:
    user_id, company_id = await an_owner_company(session)
    request_id, items = await seed_request_with_items(session, user_id, company_id)

    await apply_beslut(session, request_id, [{"item_id": str(items[0]), "decided_amount": 1200}, {"item_id": str(items[1]), "decided_amount": 800}], 2000)

    decided = await session.execute(
      text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE request_id = :r ORDER BY decided_amount DESC"), {"r": request_id}
    )
    assert [r[0] for r in decided] == [Decimal(1200), Decimal(800)]
    header = await request_header(session, request_id)
    assert header.decided_total == Decimal(2000)
    assert header.decided_at is not None
    assert header.skv_referensnummer == SKV_REF
    assert header.status == "submitted"

  async def test_rolls_back_everything_when_one_item_id_does_not_exist(self, session: AsyncSession) -> None:
    user_id, company_id = await an_owner_company(session)
    request_id, items = await seed_request_with_items(session, user_id, company_id)

    with pytest.raises(_ApplyRefused, match="not found on request"):
      await apply_beslut(session, request_id, [{"item_id": str(items[0]), "decided_amount": 1200}, {"item_id": str(uuid4()), "decided_amount": 800}], 2000)

    # The first (valid) item update must have rolled back with the rest.
    decided = await session.execute(text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": request_id})
    assert all(r[0] is None for r in decided)
    header = await request_header(session, request_id)
    assert (header.decided_total, header.decided_at, header.skv_referensnummer, header.status) == (None, None, None, "submitted")

  async def test_raises_when_the_request_id_does_not_exist(self, session: AsyncSession) -> None:
    with pytest.raises(_ApplyRefused, match=r"request .* not found"):
      await apply_beslut(session, uuid4(), [], 0, "rejected")

  async def test_rejects_a_non_array_items_payload(self, session: AsyncSession) -> None:
    user_id, company_id = await an_owner_company(session)
    request_id, _ = await seed_request_with_items(session, user_id, company_id, item_count=1)
    with pytest.raises(_ApplyRefused, match="must be a jsonb array"):
      await apply_beslut(session, request_id, {"item_id": "x"}, 0)

  async def test_security_invoker_hides_another_company_from_the_caller(self, session: AsyncSession) -> None:
    owner, company_id = await an_owner_company(session)
    await insert_company_member(session, company_id, owner)
    request_id, items = await seed_request_with_items(session, owner, company_id)
    outsider, outsider_company = await an_owner_company(session)
    await insert_company_member(session, outsider_company, outsider)

    # The outsider cannot see the request's items, so the item update hits zero rows and the RPC raises instead of writing.
    with pytest.raises(_ApplyRefused, match="not found"):
      async with as_user(session, outsider):
        await apply_beslut(session, request_id, [{"item_id": str(items[0]), "decided_amount": 1200}], 1200)
    assert (await request_header(session, request_id)).decided_at is None

    # The member can apply it through the same path.
    async with as_user(session, owner):
      await apply_beslut(session, request_id, [{"item_id": str(items[0]), "decided_amount": 700}, {"item_id": str(items[1]), "decided_amount": 500}], 1200)
    assert (await request_header(session, request_id)).decided_total == Decimal(1200)

  async def test_security_invoker_hides_an_archived_company_from_its_own_member(self, session: AsyncSession) -> None:
    owner, company_id = await an_owner_company(session)
    await insert_company_member(session, company_id, owner)
    request_id, items = await seed_request_with_items(session, owner, company_id, item_count=1)
    await archive(session, company_id)

    # user_company_ids() leaves out archived companies, so the owner's own request reads as not found.
    with pytest.raises(_ApplyRefused, match="not found on request"):
      async with as_user(session, owner):
        await apply_beslut(session, request_id, [{"item_id": str(items[0]), "decided_amount": 1200}], 1200)
    assert (await request_header(session, request_id)).decided_at is None


# ── rot-rut-link-payout-voucher.pg.test.ts ──────────────────────────────────────────────────────────────────────


async def seed_request(session: AsyncSession, company: Seeded, requested: list[int], *, decided_total: int | None = None, status: str = "submitted") -> UUID:
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, decided_total, file_name)
      VALUES (:id, :c, :u, 'rut', 'RUT 2026-08-25', :s, :t, :d, 'rut.xml')
    """),
    {"id": request_id, "c": company.company_id, "u": company.user_id, "s": status, "t": sum(requested), "d": decided_total},
  )
  for amount in requested:
    invoice_id = await insert_deduction_invoice(session, company.user_id, company.company_id, amount, date(2026, 8, 1))
    await insert_item(session, request_id, invoice_id, amount)
  return request_id


def payout_lines(bank: Decimal | int | str, receivable: Decimal | int | str) -> tuple[Line, ...]:
  bank, receivable = Decimal(str(bank)), Decimal(str(receivable))
  rounding = js_round2(receivable - bank)
  return (
    Line("1930", debit_amount=bank),
    *((Line("3740", debit_amount=rounding),) if rounding > 0 else ()),
    Line("1513", credit_amount=receivable),
  )


async def set_accounting_method(session: AsyncSession, company: Seeded, method: str) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, accounting_method) VALUES (:c, :u, :m)"),
    {"c": company.company_id, "u": company.user_id, "m": method},
  )


def two_step_lines(money_in: int, revenue: int, vat: int, account: str = "1930") -> tuple[Line, ...]:
  """A payout booked by hand the two-step way: money in against the share's revenue and moms."""
  return (Line(account, debit_amount=money_in), Line("3001", credit_amount=revenue), Line("2611", credit_amount=vat))


class Vouchers:
  """Accounted's seedVoucher took a random voucher number; here each company's vouchers count up from 1."""

  def __init__(self) -> None:
    self.numbers: dict[UUID, int] = {}

  async def __call__(self, session: AsyncSession, company: Seeded, lines: tuple[Line, ...], source_type: str = "manual") -> UUID:
    number = self.numbers[company.company_id] = self.numbers.get(company.company_id, 0) + 1
    return await insert_posted_journal_entry(
      session, company, voucher_number=number, entry_date=date(2026, 9, 1), description="Utbetalning RUT", source_type=source_type, lines=lines
    )


@pytest.fixture
def seed_voucher() -> Vouchers:
  return Vouchers()


async def link(session: AsyncSession, company_id: UUID, request_ids: list[UUID], voucher_id: UUID, dry_run: bool = False) -> dict[str, Any]:
  """The RPC's jsonb answer: the result on success, {ok: false, code, details?} on a refusal."""
  outcome = await link_rot_rut_payout_voucher(session, company_id, request_ids=[str(r) for r in request_ids], journal_entry_id=str(voucher_id), dry_run=dry_run)
  if outcome["ok"]:
    return outcome["result"]
  assert outcome["kind"] == "code", outcome
  return {"ok": False, "code": outcome["code"]}


async def request_row(session: AsyncSession, request_id: UUID) -> dict[str, Any]:
  row = (
    await session.execute(
      text("""
        SELECT status, settlement_journal_entry_id, CAST(decided_total AS text) AS decided_total, CAST(decided_at AS text) AS decided_at
        FROM rot_rut_payout_requests WHERE id = :id
      """),
      {"id": request_id},
    )
  ).one()
  return dict(row._mapping)


async def journal_count(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company_id})).scalar_one()


async def reverse(session: AsyncSession, entry_id: UUID) -> None:
  await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": entry_id})


class TestLinkRotRutPayoutVoucher:
  async def test_links_a_hand_booked_payout_with_ore_rounding_and_writes_no_journal_entry(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    request_id = await seed_request(session, company, [671], decided_total=671)
    voucher_id = await seed_voucher(session, company, payout_lines(671, "671.25"))
    before = await journal_count(session, company.company_id)

    result = await link(session, company.company_id, [request_id], voucher_id)

    assert {k: result[k] for k in ("ok", "dry_run", "already_linked", "expected_total", "voucher_1513_credit", "bank_amount", "rounding")} == {
      "ok": True,
      "dry_run": False,
      "already_linked": False,
      "expected_total": Decimal(671),
      "voucher_1513_credit": Decimal("671.25"),
      "bank_amount": Decimal(671),
      "rounding": Decimal("0.25"),
    }
    row = await request_row(session, request_id)
    assert (row["status"], row["settlement_journal_entry_id"], row["decided_total"]) == ("paid", voucher_id, "671.00")
    items = await session.execute(text("SELECT CAST(decided_amount AS text) FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": request_id})
    assert [r[0] for r in items] == ["671.00"]
    assert await journal_count(session, company.company_id) == before

  async def test_dry_run_checks_everything_and_writes_nothing(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    request_id = await seed_request(session, company, [1000])
    voucher_id = await seed_voucher(session, company, payout_lines(1000, 1000))

    result = await link(session, company.company_id, [request_id], voucher_id, dry_run=True)

    assert (result["ok"], result["dry_run"]) == (True, True)
    row = await request_row(session, request_id)
    assert (row["status"], row["settlement_journal_entry_id"], row["decided_at"]) == ("submitted", None, None)

  async def test_links_a_bundle_and_marks_a_reduced_beslut_partially_paid(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    full = await seed_request(session, company, [500])
    reduced = await seed_request(session, company, [800], decided_total=600)
    voucher_id = await seed_voucher(session, company, payout_lines(1100, 1100))

    assert (await link(session, company.company_id, [full, reduced], voucher_id))["ok"] is True
    assert (await request_row(session, full))["status"] == "paid"
    assert (await request_row(session, reduced))["status"] == "partially_paid"

  async def test_a_double_link_is_idempotent(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    request_id = await seed_request(session, company, [1000])
    voucher_id = await seed_voucher(session, company, payout_lines(1000, 1000))

    assert (await link(session, company.company_id, [request_id], voucher_id))["ok"] is True
    again = await link(session, company.company_id, [request_id], voucher_id)
    assert (again["ok"], again["already_linked"]) == (True, True)

  async def test_refuses_a_begaran_already_linked_to_another_verifikat(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    request_id = await seed_request(session, company, [1000])
    first = await seed_voucher(session, company, payout_lines(1000, 1000))
    second = await seed_voucher(session, company, payout_lines(1000, 1000))

    assert (await link(session, company.company_id, [request_id], first))["ok"] is True
    assert (await link(session, company.company_id, [request_id], second))["code"] == "ROT_RUT_LINK_ALREADY_SETTLED"

  async def test_refuses_amounts_that_do_not_match_the_begaran(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    request_id = await seed_request(session, company, [1000])
    too_small = await seed_voucher(session, company, payout_lines(999, 999))
    too_large = await seed_voucher(session, company, payout_lines(1001, 1001))
    no_receivable = await seed_voucher(session, company, (Line("1930", debit_amount=1000), Line("3001", credit_amount=1000)))

    for voucher_id in (too_small, too_large, no_receivable):
      assert (await link(session, company.company_id, [request_id], voucher_id))["code"] == "ROT_RUT_LINK_AMOUNT_MISMATCH"
    assert (await request_row(session, request_id))["settlement_journal_entry_id"] is None

  # kontantmetodens two steps (#93)

  async def test_links_a_hand_booked_payout_of_revenue_and_moms_from_the_bank_or_set_off_on_the_skattekonto(
    self, session: AsyncSession, seed_voucher: Vouchers
  ) -> None:
    company = await seed_company(session)
    await set_accounting_method(session, company, "cash")
    from_bank = await seed_request(session, company, [3750])
    set_off = await seed_request(session, company, [1250])
    bank_voucher = await seed_voucher(session, company, two_step_lines(3750, 3000, 750))
    skattekonto_voucher = await seed_voucher(session, company, two_step_lines(1250, 1000, 250, "1630"), "system")
    before = await journal_count(session, company.company_id)

    result = await link(session, company.company_id, [from_bank], bank_voucher)
    assert {k: result[k] for k in ("ok", "expected_total", "voucher_1513_credit", "share_credit", "bank_amount", "rounding")} == {
      "ok": True,
      "expected_total": 3750,
      "voucher_1513_credit": 0,
      "share_credit": 3750,
      "bank_amount": 3750,
      "rounding": 0,
    }
    second = await link(session, company.company_id, [set_off], skattekonto_voucher)
    assert (second["ok"], second["share_credit"]) == (True, 1250)
    for request_id, voucher_id in ((from_bank, bank_voucher), (set_off, skattekonto_voucher)):
      row = await request_row(session, request_id)
      assert (row["status"], row["settlement_journal_entry_id"]) == ("paid", voucher_id)
    assert await journal_count(session, company.company_id) == before

  async def test_a_1513_payout_keeps_working_and_reports_no_share(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    await set_accounting_method(session, company, "cash")
    request_id = await seed_request(session, company, [1000])
    voucher_id = await seed_voucher(session, company, payout_lines(1000, 1000))
    result = await link(session, company.company_id, [request_id], voucher_id)
    assert (result["ok"], result["voucher_1513_credit"], result["share_credit"], result["rounding"]) == (True, 1000, 0, 0)

  async def test_never_takes_anything_else_of_that_amount_for_a_payout(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    await set_accounting_method(session, company, "cash")
    request_id = await seed_request(session, company, [3750])
    share = (Line("3001", credit_amount=3000), Line("2611", credit_amount=750))
    refused_vouchers = {
      "customer payment": await seed_voucher(session, company, two_step_lines(3750, 3000, 750), "invoice_cash_payment"),
      "other account": await seed_voucher(
        session, company, (Line("1930", debit_amount=3750), Line("3001", credit_amount=3000), Line("2440", credit_amount=750))
      ),
      "wrong amount": await seed_voucher(session, company, two_step_lines(3751, 3001, 750)),
      "no money in": await seed_voucher(session, company, (Line("6570", debit_amount=3750), *share)),
      # Not upstream's: the share booked in full, with another cost on the same verifikat, or with the money 1 kr short.
      "another cost": await seed_voucher(
        session, company, (Line("1930", debit_amount=3750), *share, Line("5410", debit_amount=100), Line("2440", credit_amount=100))
      ),
      "money short": await seed_voucher(session, company, (Line("1930", debit_amount=3749), Line("3740", debit_amount=1), *share)),
    }

    for name, voucher_id in refused_vouchers.items():
      assert (await link(session, company.company_id, [request_id], voucher_id)).get("code") == "ROT_RUT_LINK_AMOUNT_MISMATCH", name
    assert (await request_row(session, request_id))["settlement_journal_entry_id"] is None

  async def test_faktureringsmetoden_keeps_the_share_on_1513_the_two_step_shape_is_refused(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    await set_accounting_method(session, company, "accrual")
    request_id = await seed_request(session, company, [3750])
    voucher_id = await seed_voucher(session, company, two_step_lines(3750, 3000, 750))
    assert (await link(session, company.company_id, [request_id], voucher_id)).get("code") == "ROT_RUT_LINK_AMOUNT_MISMATCH"

  async def test_refuses_cancelled_begaran_and_reversed_or_storno_verifikat(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    cancelled = await seed_request(session, company, [1000], status="cancelled")
    open_request = await seed_request(session, company, [1000])
    voucher_id = await seed_voucher(session, company, payout_lines(1000, 1000))
    storno = await seed_voucher(session, company, payout_lines(1000, 1000), "storno")
    reversed_id = await seed_voucher(session, company, payout_lines(1000, 1000))
    await reverse(session, reversed_id)

    assert (await link(session, company.company_id, [cancelled], voucher_id))["code"] == "ROT_RUT_SETTLE_INVALID_STATE"
    assert (await link(session, company.company_id, [open_request], storno))["code"] == "ROT_RUT_LINK_VOUCHER_NOT_ELIGIBLE"
    assert (await link(session, company.company_id, [open_request], reversed_id))["code"] == "ROT_RUT_LINK_VOUCHER_NOT_ELIGIBLE"

  async def test_cross_company_access_is_refused_whichever_side_is_foreign(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    mine = await seed_company(session)
    theirs = await seed_company(session)
    my_request = await seed_request(session, mine, [1000])
    their_request = await seed_request(session, theirs, [1000])
    my_voucher = await seed_voucher(session, mine, payout_lines(1000, 1000))
    their_voucher = await seed_voucher(session, theirs, payout_lines(1000, 1000))

    assert (await link(session, mine.company_id, [their_request], my_voucher))["code"] == "ROT_RUT_REQUEST_NOT_FOUND"
    assert (await link(session, mine.company_id, [my_request], their_voucher))["code"] == "ROT_RUT_LINK_VOUCHER_NOT_FOUND"

    # A member of the other company sees nothing, even when it names the right company id.
    async with as_user(session, theirs.user_id):
      assert (await link(session, mine.company_id, [my_request], my_voucher))["code"] == "ROT_RUT_REQUEST_NOT_FOUND"
    assert (await request_row(session, my_request))["settlement_journal_entry_id"] is None

  async def test_a_member_of_an_archived_company_is_refused(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    mine = await seed_company(session)
    request_id = await seed_request(session, mine, [1000])
    voucher_id = await seed_voucher(session, mine, payout_lines(1000, 1000))
    await archive(session, mine.company_id)

    async with as_user(session, mine.user_id):
      assert (await link(session, mine.company_id, [request_id], voucher_id))["code"] == "ROT_RUT_REQUEST_NOT_FOUND"
    assert (await request_row(session, request_id))["settlement_journal_entry_id"] is None

  async def test_a_reversal_releases_the_link_and_keeps_the_beslut(self, session: AsyncSession, seed_voucher: Vouchers) -> None:
    company = await seed_company(session)
    request_id = await seed_request(session, company, [1000], decided_total=1000)
    voucher_id = await seed_voucher(session, company, payout_lines(1000, 1000))
    assert (await link(session, company.company_id, [request_id], voucher_id))["ok"] is True

    await reverse(session, voucher_id)

    row = await request_row(session, request_id)
    assert (row["settlement_journal_entry_id"], row["status"], row["decided_total"]) == (None, "paid", "1000.00")
    # And it can be settled again.
    again = await seed_voucher(session, company, payout_lines(1000, 1000))
    assert (await link(session, company.company_id, [request_id], again))["ok"] is True


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "rot_rut_link_payout") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(scratch_url, pool_size=3)
  try:
    yield engine
  finally:
    await engine.dispose()


async def test_two_parallel_links_of_one_verifikat_end_with_one_winner(scratch_engine: AsyncEngine) -> None:
  async with AsyncSession(scratch_engine, expire_on_commit=False) as seed:
    company = await seed_company(seed)
    a = await seed_request(seed, company, [1000])
    b = await seed_request(seed, company, [1000])
    voucher_id = await Vouchers()(seed, company, payout_lines(1000, 1000))
    await seed.commit()

  async with AsyncSession(scratch_engine, expire_on_commit=False) as first, AsyncSession(scratch_engine, expire_on_commit=False) as second:
    sessions = {
      asyncio.create_task(link(first, company.company_id, [a], voucher_id)): first,
      asyncio.create_task(link(second, company.company_id, [b], voucher_id)): second,
    }
    # The verifikat's advisory lock lets one link through; the other waits for that transaction to end.
    done, pending = await asyncio.wait(sessions, return_when=asyncio.FIRST_COMPLETED)
    assert len(done) == 1
    winner = done.pop()
    await sessions[winner].commit()
    loser = pending.pop()
    results = [winner.result(), await loser]
    await sessions[loser].commit()

  assert [r["ok"] for r in results] == [True, False]
  assert results[1]["code"] == "ROT_RUT_LINK_VOUCHER_IN_USE"
  async with AsyncSession(scratch_engine) as check:
    linked = await check.execute(text("SELECT id FROM rot_rut_payout_requests WHERE settlement_journal_entry_id = :je"), {"je": voucher_id})
    assert len(linked.all()) == 1
