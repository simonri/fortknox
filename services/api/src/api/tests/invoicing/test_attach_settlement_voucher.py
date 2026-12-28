"""Port of src/lib/invoices/__tests__/attach-settlement-voucher.test.ts (16 cases).

The TS mocked the attach_supplier_invoice_settlement_voucher RPC, the supplier invoice read and the two
voucher-ref-resolver reads, and kept the index and the dated resolution real. Here the reads run against real rows: a
closed 2025 and an open 2026 fiscal year, posted verifikat carrying source voucher refs, and supplier invoices. The
RPC is purchasing's (a PortStub until purchasing lands), so it is answered from a queue as the TS's rpc mock was.
"""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.invoices.attach_settlement_voucher import attach_settlement_vouchers_batch, attach_supplier_invoice_settlement_voucher, parse_source_voucher_ref
from api.supplier_invoices import service as supplier_invoices_service
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.fixtures.pg import Seeded, insert_balanced_lines, insert_draft_journal_entry, insert_fiscal_period, post, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


class Rpc:
  """The RPC mock: each call is recorded with its p_* arguments and answered from the queue (or `default`). An
  Exception answer is the transport error."""

  def __init__(self, default: Any = None) -> None:
    self.calls: list[dict[str, Any]] = []
    self.queue: list[Any] = []
    self.default = default

  async def __call__(
    self,
    session: AsyncSession,
    *,
    supplier_invoice_id: str,
    journal_entry_id: str,
    user_id: Any,
    company_id: Any,
    notes: str | None,
    dry_run: bool,
    **basis: str,
  ) -> Any:
    self.calls.append(
      {
        "p_supplier_invoice_id": supplier_invoice_id,
        "p_journal_entry_id": journal_entry_id,
        "p_user_id": user_id,
        "p_company_id": company_id,
        "p_notes": notes,
        "p_dry_run": dry_run,
        **{f"p_{key}": value for key, value in basis.items()},
      }
    )
    answer = self.queue.pop(0) if self.queue else self.default
    if isinstance(answer, Exception):
      raise answer
    return answer


def transport_error(message: str) -> DBAPIError:
  return DBAPIError("SELECT attach_supplier_invoice_settlement_voucher(...)", None, Exception(message))


def ok_result(**over: Any) -> dict[str, Any]:
  return {
    "ok": True,
    "dry_run": False,
    "payment_id": "pay-1",
    "supplier_invoice_id": "si-1",
    "journal_entry_id": "je-342",
    "payment_date": "2026-05-07",
    "amount": 1250,
    "voucher_capacity_after": 0,
    **over,
  }


@pytest.fixture
def install_rpc(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Rpc]:
  def install(default: Any = None) -> Rpc:
    rpc = Rpc(default)
    monkeypatch.setattr(supplier_invoices_service, "attach_supplier_invoice_settlement_voucher", rpc)
    return rpc

  return install


class World:
  """A company with a closed 2025 and an open 2026 fiscal year."""

  def __init__(self, session: AsyncSession, seeded: Seeded, fp_2025: UUID) -> None:
    self.session = session
    self.seeded = seeded
    self.periods = {"fp-2025": fp_2025, "fp-2026": seeded.fiscal_period_id}
    self._voucher_number = 0

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id

  @property
  def user_id(self) -> UUID:
    return self.seeded.user_id

  async def voucher(self, period: str, entry_date: str, number: int, series: str = "V") -> str:
    """An imported verifikat carrying source ref `<series><number>`, posted in its fiscal year."""
    self._voucher_number += 1
    entry = await insert_draft_journal_entry(
      self.session,
      self.seeded,
      voucher_number=self._voucher_number,
      entry_date=date.fromisoformat(entry_date),
      fiscal_period_id=self.periods[period],
    )
    await self.session.execute(
      text("UPDATE journal_entries SET source_voucher_series = :s, source_voucher_number = :n WHERE id = :id"), {"s": series, "n": number, "id": entry}
    )
    await insert_balanced_lines(self.session, entry)
    await post(self.session, entry)
    return str(entry)

  async def invoice(self, number: str, invoice_date: str) -> str:
    return str(
      await insert_supplier_invoice(
        self.session, self.company_id, self.user_id, status="paid", supplier_invoice_number=number, invoice_date=date.fromisoformat(invoice_date)
      )
    )

  async def close_2025(self) -> None:
    await self.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": self.periods["fp-2025"]})

  async def batch(self, links: list[Any], **options: Any) -> dict[str, Any]:
    return await attach_settlement_vouchers_batch(self.session, {"companyId": str(self.company_id), "userId": str(self.user_id), "links": links, **options})


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  seeded = await seed_company(session)
  fp_2025 = await insert_fiscal_period(session, seeded.user_id, seeded.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
  return World(session, seeded, fp_2025)


LINK = {"supplier_invoice_number": "1001", "voucher": "V342", "voucher_date": "2026-05-07"}


async def seed_default(world: World) -> tuple[str, str]:
  """seed({}): invoice 1001 and verifikat V342 in 2026."""
  invoice = await world.invoice("1001", "2026-04-01")
  voucher = await world.voucher("fp-2026", "2026-05-07", 342)
  await world.close_2025()
  return invoice, voucher


# ── parseSourceVoucherRef ────────────────────────────────────────────────────────────────────────────────────────


class TestParseSourceVoucherRef:
  def test_reads_a_series_and_a_positive_number_case_and_spacing_aside(self) -> None:
    assert parse_source_voucher_ref("V342") == {"series": "V", "number": 342}
    assert parse_source_voucher_ref(" v 7 ") == {"series": "V", "number": 7}
    assert parse_source_voucher_ref("AB12") == {"series": "AB", "number": 12}

  def test_refuses_anything_that_is_not_a_series_plus_a_positive_number(self) -> None:
    for bad in ("342", "V", "V0", "V-3", "V3.5", "", "  ", "V342X", None, 342):
      assert parse_source_voucher_ref(bad) is None, bad


# ── attachSupplierInvoiceSettlementVoucher ───────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestAttachSupplierInvoiceSettlementVoucher:
  async def test_passes_the_pair_to_the_rpc_and_maps_the_result(self, session: AsyncSession, install_rpc: Callable[..., Rpc]) -> None:
    rpc = install_rpc(ok_result())
    result = await attach_supplier_invoice_settlement_voucher(
      session, {"companyId": "co-1", "userId": "user-1", "supplierInvoiceId": "si-1", "journalEntryId": "je-342", "notes": "Bokio V342"}
    )
    assert rpc.calls == [
      {
        "p_supplier_invoice_id": "si-1",
        "p_journal_entry_id": "je-342",
        "p_user_id": "user-1",
        "p_company_id": "co-1",
        "p_notes": "Bokio V342",
        "p_dry_run": False,
      }
    ]
    assert result == {
      "ok": True,
      "dryRun": False,
      "paymentId": "pay-1",
      "supplierInvoiceId": "si-1",
      "journalEntryId": "je-342",
      "paymentDate": "2026-05-07",
      "amount": 1250,
      "voucherCapacityAfter": 0,
    }

  async def test_sends_the_basis_only_when_the_door_names_one(self, session: AsyncSession, install_rpc: Callable[..., Rpc]) -> None:
    rpc = install_rpc(ok_result())
    await attach_supplier_invoice_settlement_voucher(
      session,
      {"companyId": "co-1", "userId": "user-1", "supplierInvoiceId": "si-1", "journalEntryId": "je-342", "linkBasis": "import_carried_over"},
    )
    assert rpc.calls[0]["p_link_basis"] == "import_carried_over"

  async def test_hands_a_refusal_back_with_its_code_and_details(self, session: AsyncSession, install_rpc: Callable[..., Rpc]) -> None:
    install_rpc({"ok": False, "code": "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE", "details": {"accounting_method": "cash"}})
    result = await attach_supplier_invoice_settlement_voucher(
      session, {"companyId": "co-1", "userId": "user-1", "supplierInvoiceId": "si-1", "journalEntryId": "je-1"}
    )
    assert result == {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE", "details": {"accounting_method": "cash"}}

  async def test_reports_a_transport_error_and_a_malformed_result_as_db_error_never_as_success(
    self, session: AsyncSession, install_rpc: Callable[..., Rpc]
  ) -> None:
    params = {"companyId": "co-1", "userId": "user-1", "supplierInvoiceId": "si-1", "journalEntryId": "je-1"}
    install_rpc(transport_error("connection reset"))
    assert await attach_supplier_invoice_settlement_voucher(session, params) == {
      "ok": False,
      "code": "ATTACH_SI_SETTLEMENT_DB_ERROR",
      "details": {"reason": "connection reset"},
    }
    install_rpc(None)
    result = await attach_supplier_invoice_settlement_voucher(session, params)
    assert result["ok"] is False
    assert result["code"] == "ATTACH_SI_SETTLEMENT_DB_ERROR"


# ── attachSettlementVouchersBatch ────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
class TestAttachSettlementVouchersBatch:
  async def test_resolves_the_customers_numbers_to_ids_and_attaches(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    invoice, voucher = await seed_default(world)
    rpc = install_rpc(ok_result())

    result = await world.batch([LINK], notes="crm#110")

    assert len(rpc.calls) == 1
    assert rpc.calls[0] | {"p_supplier_invoice_id": invoice, "p_journal_entry_id": voucher, "p_notes": "crm#110", "p_dry_run": False} == rpc.calls[0]
    assert result["counts"]["attached"] == 1
    report = result["reports"][0]
    assert (report["index"], report["outcome"], report["supplierInvoiceId"], report["journalEntryId"], report["amount"], report["paymentDate"]) == (
      0,
      "attached",
      invoice,
      voucher,
      1250,
      "2026-05-07",
    )

  async def test_lets_the_date_pick_the_fiscal_year_when_the_old_system_reused_the_number(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    await world.invoice("1001", "2026-04-01")
    v_2025 = await world.voucher("fp-2025", "2025-03-01", 342)
    await world.voucher("fp-2026", "2026-05-07", 342)
    await world.close_2025()
    rpc = install_rpc(ok_result())

    await world.batch([{**LINK, "voucher_date": "2025-03-01"}])

    assert rpc.calls[0]["p_journal_entry_id"] == v_2025

  async def test_never_calls_the_rpc_for_a_pair_it_cannot_resolve_to_exactly_one_of_each(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    await world.invoice("1001", "2026-04-01")
    await world.invoice("1001", "2026-06-01")
    await world.invoice("2002", "2026-04-01")
    await world.voucher("fp-2026", "2026-05-07", 9)
    await world.voucher("fp-2026", "2026-05-08", 9)
    await world.close_2025()
    rpc = install_rpc(None)

    result = await world.batch(
      [
        {"supplier_invoice_number": "9999", "voucher": "V342", "voucher_date": "2026-05-07"},
        {"supplier_invoice_number": "1001", "voucher": "V342", "voucher_date": "2026-05-07"},
        {"supplier_invoice_number": "2002", "voucher": "V777", "voucher_date": "2026-05-07"},
        # Two imported verifikat carry V9 in 2026: ambiguous, so unresolved.
        {"supplier_invoice_number": "2002", "voucher": "V9", "voucher_date": "2026-05-07"},
        # The date falls in no fiscal year this company has.
        {"supplier_invoice_number": "2002", "voucher": "V9", "voucher_date": "2019-05-07"},
      ]
    )

    assert rpc.calls == []
    assert [r["outcome"] for r in result["reports"]] == [
      "invoice_not_found",
      "invoice_ambiguous",
      "voucher_not_found",
      "voucher_not_found",
      "voucher_not_found",
    ]
    assert "add invoice_date" in result["reports"][1]["reason"]

  async def test_uses_invoice_date_to_tell_two_invoices_with_one_number_apart(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    await world.invoice("1001", "2026-04-01")
    si_b = await world.invoice("1001", "2026-06-01")
    await world.voucher("fp-2026", "2026-05-07", 342)
    rpc = install_rpc(ok_result())

    await world.batch([{**LINK, "invoice_date": "2026-06-01"}])

    assert rpc.calls[0]["p_supplier_invoice_id"] == si_b

  async def test_reports_malformed_rows_without_stopping_the_batch(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    await seed_default(world)
    rpc = install_rpc(ok_result())

    result = await world.batch(
      [
        {**LINK, "supplier_invoice_number": "  "},
        {**LINK, "voucher": "342"},
        {**LINK, "voucher_date": "7/5 2026"},
        {**LINK, "invoice_date": "april"},
        None,
        LINK,
      ]
    )

    assert [r["outcome"] for r in result["reports"]] == ["invalid_input", "invalid_input", "invalid_input", "invalid_input", "invalid_input", "attached"]
    assert [r["reason"] for r in result["reports"][:4]] == [
      "supplier_invoice_number is missing",
      "voucher must be a series and a positive number, like V342",
      "voucher_date must be YYYY-MM-DD",
      "invoice_date must be YYYY-MM-DD",
    ]
    assert len(rpc.calls) == 1
    assert result["total"] == 6

  async def test_sorts_rpc_refusals_an_attached_pair_is_already_linked_a_transport_failure_is_an_error(
    self, world: World, install_rpc: Callable[..., Rpc]
  ) -> None:
    for number in ("1001", "1002", "1003"):
      await world.invoice(number, "2026-04-01")
    await world.voucher("fp-2026", "2026-05-07", 342)
    rpc = install_rpc()
    rpc.queue = [
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_ALREADY_LINKED"},
      {"ok": False, "code": "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE", "details": {"accounting_method": "cash"}},
      transport_error("timeout"),
    ]

    result = await world.batch([{**LINK, "supplier_invoice_number": n} for n in ("1001", "1002", "1003")])

    assert [(r["outcome"], r.get("code")) for r in result["reports"]] == [
      ("already_linked", "ATTACH_SI_SETTLEMENT_ALREADY_LINKED"),
      ("refused", "ATTACH_SI_SETTLEMENT_NO_SETTLEMENT_SIDE"),
      ("error", "ATTACH_SI_SETTLEMENT_DB_ERROR"),
    ]
    counts = result["counts"]
    assert (counts["already_linked"], counts["refused"], counts["error"], counts["attached"]) == (1, 1, 1, 0)


@pytest.mark.asyncio
class TestDryRunAgreesWithTheRunThatFollowsIt:
  async def test_asks_the_rpc_to_check_without_writing_and_reports_would_attach(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    await seed_default(world)
    rpc = install_rpc(ok_result(dry_run=True, payment_id=None))

    result = await world.batch([LINK], dryRun=True)

    assert rpc.calls[0]["p_dry_run"] is True
    assert result["dryRun"] is True
    assert (result["counts"]["would_attach"], result["counts"]["attached"]) == (1, 0)

  async def test_refuses_the_pair_that_would_overrun_a_batch_payment_verifikat_as_the_real_run_will(
    self, world: World, install_rpc: Callable[..., Rpc]
  ) -> None:
    for number in ("1001", "1002", "1003"):
      await world.invoice(number, "2026-04-01")
    await world.voucher("fp-2026", "2026-05-07", 342)
    # The verifikat's settlement side is 3000 and nothing is stored yet, so the RPC, which sees only what is stored,
    # passes all three on their own.
    rpc = install_rpc()
    rpc.queue = [
      ok_result(dry_run=True, payment_id=None, amount=1000, voucher_capacity_after=2000),
      ok_result(dry_run=True, payment_id=None, amount=2000, voucher_capacity_after=1000),
      ok_result(dry_run=True, payment_id=None, amount=500, voucher_capacity_after=2500),
    ]

    result = await world.batch([{**LINK, "supplier_invoice_number": n} for n in ("1001", "1002", "1003")], dryRun=True)

    assert [r["outcome"] for r in result["reports"]] == ["would_attach", "would_attach", "refused"]
    assert result["reports"][2]["code"] == "ATTACH_SI_SETTLEMENT_EXCEEDS_VOUCHER"
    assert result["reports"][2]["details"] == {"unexplained": 500, "capacity": 0, "planned_in_batch": 3000}

  async def test_refuses_a_second_pair_for_an_invoice_the_batch_has_already_explained_without_asking_the_rpc(
    self, world: World, install_rpc: Callable[..., Rpc]
  ) -> None:
    await world.invoice("1001", "2026-04-01")
    await world.voucher("fp-2026", "2026-05-07", 342)
    await world.voucher("fp-2026", "2026-05-08", 343)
    rpc = install_rpc(ok_result(dry_run=True, payment_id=None))

    result = await world.batch([LINK, {**LINK, "voucher": "V343", "voucher_date": "2026-05-08"}], dryRun=True)

    assert len(rpc.calls) == 1
    assert [(r["outcome"], r.get("code")) for r in result["reports"]] == [
      ("would_attach", None),
      ("refused", "ATTACH_SI_SETTLEMENT_NOTHING_TO_EXPLAIN"),
    ]

  async def test_keeps_no_tally_on_a_real_run_the_rpc_sees_the_stored_rows_and_judges_for_itself(self, world: World, install_rpc: Callable[..., Rpc]) -> None:
    await world.invoice("1001", "2026-04-01")
    await world.invoice("1002", "2026-04-01")
    await world.voucher("fp-2026", "2026-05-07", 342)
    rpc = install_rpc()
    rpc.queue = [ok_result(amount=1000, voucher_capacity_after=0), {"ok": False, "code": "ATTACH_SI_SETTLEMENT_EXCEEDS_VOUCHER"}]

    result = await world.batch([{**LINK, "supplier_invoice_number": n} for n in ("1001", "1002")])

    assert len(rpc.calls) == 2
    assert [r["outcome"] for r in result["reports"]] == ["attached", "refused"]
