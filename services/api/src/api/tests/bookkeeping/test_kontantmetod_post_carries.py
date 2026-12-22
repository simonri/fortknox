"""postKontantmetodCutoff per invoice (#3440), of src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.test.ts: one
year_end verifikat per invoice on period end, its link, the storno of a carry that could not be linked, and the
correction of a cash verifikat booked before the cut-off.

The TS mocked createJournalEntry, reverseEntry, correctEntry, the link RPC and the anchoring. Here the engine posts and
stornoes for real (spied on); record_kontantmetod_cutoff_link answers from a queue, as the TS's RPC did, and
correct_entry and the anchoring are recorded: each has tests of its own.

All wait for kontantmetod-cutoff.ts at the pin (bookkeeping.delta.27, behind_pin). test_kontantmetod_post.py keeps the
aggregate pair of the previous pin until then.
"""

from dataclasses import asdict
from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import customer_invoice_underlag, engine, kontantmetod_cutoff, storno_service, supplier_invoice_underlag
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.bookkeeping.test_kontantmetod_collect import company
from api.tests.bookkeeping.test_kontantmetod_cutoff import C_CUSTOMER, C_SUPPLIER, E_CUSTOMER, E_SUPPLIER, MANUAL_LINES, cr, dr, manual_target, shape
from api.tests.bookkeeping.test_kontantmetod_post import Calls
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [
  pytest.mark.asyncio,
  behind_pin("files", "src/lib/core/bookkeeping/kontantmetod-cutoff.ts", "one carry verifikat per invoice, no vändning (#3440)"),
]

# The head module, untyped: the port at the previous pin has none of the per-invoice names.
cutoff: Any = kontantmetod_cutoff

ALREADY_LINKED: dict[str, Any] = {"ok": False, "code": "CUTOFF_INVOICE_ALREADY_LINKED"}
LINK_ARGS = ("company_id", "fiscal_period_id", "journal_entry_id", "invoice_id", "supplier_invoice_id")


class Writer:
  """The writer over a company with fiscal years 2026 and 2027. `links` queues what the link answers (linked when it
  runs out); `order` names the ledger calls in order."""

  def __init__(self, session: AsyncSession, s: Seeded, fp2: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.s, self.fp2, self.monkeypatch = session, s, fp2, monkeypatch
    self.links: list[Any] = []
    self.linked: list[dict[str, Any]] = []
    self.anchored: list[tuple[str, str]] = []
    self.corrections: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.refuse_correction: Exception | None = None
    self.created = self.spy("create_journal_entry")
    self.reversed = self.spy("reverse_entry")
    monkeypatch.setattr(cutoff, "record_kontantmetod_cutoff_link", self.record_link)
    monkeypatch.setattr(storno_service, "correct_entry", self.correct_entry)
    anchors = (
      ("customer", customer_invoice_underlag, "anchor_customer_invoice_document"),
      ("supplier", supplier_invoice_underlag, "anchor_supplier_invoice_document"),
    )
    for side, module, name in anchors:
      monkeypatch.setattr(module, name, self.anchor(side))
      monkeypatch.setattr(cutoff, name, self.anchor(side), raising=False)

  def spy(self, name: str, **kwargs: Any) -> Calls:
    real = getattr(engine, name)
    calls = Calls(real.real if isinstance(real, Calls) else real, **kwargs)
    self.monkeypatch.setattr(engine, name, calls)
    return calls

  def anchor(self, side: str) -> Any:
    async def fake(session: Any, company_id: Any, invoice_id: str, *_: Any) -> None:
      self.anchored.append((side, invoice_id))

    return fake

  async def record_link(self, session: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    given = {**dict(zip(LINK_ARGS, args, strict=False)), **kwargs}
    self.linked.append({name: None if given.get(name) is None else str(given[name]) for name in LINK_ARGS})
    answer = self.links.pop(0) if self.links else {"ok": True}
    if isinstance(answer, Exception):
      raise answer
    return answer

  async def correct_entry(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
    # The carry is in the books by now.
    self.corrections.append((args, kwargs))
    if self.refuse_correction:
      raise self.refuse_correction
    return {"reversal": {"id": "storno-e"}, "corrected": {"id": "k-1"}}

  async def post(self, plans: list[Any], **over: Any) -> Any:
    return await cutoff.post_kontantmetod_cutoff(
      self.session,
      self.s.company_id,
      self.s.user_id,
      **{"fiscal_period_id": str(self.s.fiscal_period_id), "period_end": "2026-12-31", "plans": plans, **over},
    )

  async def rows(self) -> dict[str, Any]:
    result = await self.session.execute(
      text("SELECT id::text, status, entry_date::text, reverses_id::text, source_type FROM journal_entries WHERE company_id = :c"), {"c": self.s.company_id}
    )
    return {row["id"]: row for row in result.mappings()}

  async def book(self, number: int, entry_date: date, lines: list[dict[str, Any]]) -> str:
    """A posted verifikat, its foreign amount set on the row (the fixture's Line has none)."""
    period = self.s.fiscal_period_id if entry_date.year == 2026 else self.fp2
    booked = [Line(**{k: v for k, v in line.items() if k != "amount_in_currency"}) for line in lines]
    entry_id = await insert_posted_journal_entry(
      self.session, self.s, voucher_number=number, fiscal_period_id=period, entry_date=entry_date, description="Kontantbetalning", lines=booked
    )
    await self.replica("SELECT set_config('session_replication_role', 'replica', true)")
    for line in lines:
      if "amount_in_currency" in line:
        await self.replica(
          "UPDATE journal_entry_lines SET amount_in_currency = :a WHERE journal_entry_id = :e AND account_number = :n",
          a=line["amount_in_currency"],
          e=entry_id,
          n=line["account_number"],
        )
    await self.replica("SELECT set_config('session_replication_role', 'origin', true)")
    return str(entry_id)

  async def replica(self, sql: str, **params: Any) -> None:
    await self.session.execute(text(sql), params)

  async def continue_series_after(self, number: int) -> None:
    await self.session.execute(
      text("INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', :n)"),
      {"c": self.s.company_id, "u": self.s.user_id, "p": self.s.fiscal_period_id, "n": number},
    )


@pytest_asyncio.fixture
async def writer(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Writer:
  install_year_end_fakes(monkeypatch)
  s, fp2 = await company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1513", "1930", "2440", "2611", "2641", "3001", "6110")
  return Writer(session, s, fp2, monkeypatch)


def plan(invoice_id: str, side: str = "customer", **over: Any) -> Any:
  reference = invoice_id.upper()
  return cutoff.KontantmetodCarryPlan(
    **{
      "side": side,
      "invoice_id": invoice_id,
      "reference": reference,
      "credit_note": False,
      "mode": "full",
      "description": cutoff.kontantmetod_carry_description(side, reference, False),
      "notes": f"Årsomföring kontantmetoden, BFL 5 kap 2 §, faktura {reference}",
      "lines": C_CUSTOMER if side == "customer" else C_SUPPLIER,
      "total": 1250 if side == "customer" else 500,
      **over,
    }
  )


class TestPostKontantmetodCutoffPerInvoice:
  async def test_posts_one_year_end_verifikat_per_invoice_on_period_end_and_links_each(self, writer: Writer) -> None:
    result = await writer.post([plan("inv-1"), plan("si-1", "supplier")])
    period, company_id = str(writer.s.fiscal_period_id), str(writer.s.company_id)
    assert [(p.side, p.invoice_id, p.reference) for p in result.posted] == [("customer", "inv-1", "INV-1"), ("supplier", "si-1", "SI-1")]
    assert (result.compensated, result.corrected, result.correction_failed, result.remaining) == ([], [], [], 0)
    first, second = (p.entry_id for p in result.posted)
    assert writer.created.calls[0][1:4] == (
      writer.s.company_id,
      writer.s.user_id,
      {
        "fiscal_period_id": period,
        "entry_date": "2026-12-31",
        "description": "Kundfaktura INV-1: obetald vid bokslut (kontantmetoden)",
        "source_type": "year_end",
        "source_id": period,
        "notes": "Årsomföring kontantmetoden, BFL 5 kap 2 §, faktura INV-1",
        "lines": C_CUSTOMER,
      },
    )
    base = {"company_id": company_id, "fiscal_period_id": period}
    assert writer.linked == [
      {**base, "journal_entry_id": first, "invoice_id": "inv-1", "supplier_invoice_id": None},
      {**base, "journal_entry_id": second, "invoice_id": None, "supplier_invoice_id": "si-1"},
    ]
    assert writer.anchored == [("customer", "inv-1"), ("supplier", "si-1")]
    assert writer.reversed.calls == []
    rows = await writer.rows()
    assert {(r["status"], r["entry_date"], r["source_type"]) for r in rows.values()} == {("posted", "2026-12-31", "year_end")}
    assert set(rows) == {first, second}

  async def test_refuses_before_posting_anything_while_an_invoice_has_an_unusable_moms_setting(self, writer: Writer) -> None:
    with pytest.raises(ValueError, match="saknar momsinställning"):
      await writer.post([plan("inv-1")], unknown_vat_treatment=["F-9"])
    with pytest.raises(ValueError, match="momsfri momsinställning"):
      await writer.post([plan("inv-1")], stray_vat_on_zero_rate=["F-8"])
    assert writer.created.calls == []

  async def test_stornoes_a_carry_on_period_end_when_the_invoice_was_linked_meanwhile_and_goes_on(self, writer: Writer) -> None:
    writer.links = [ALREADY_LINKED, {"ok": True}]
    result = await writer.post([plan("inv-1"), plan("inv-2")])
    [compensated] = result.compensated
    assert writer.reversed.calls[0][1:] == (writer.s.company_id, writer.s.user_id, compensated.entry_id, "2026-12-31")
    assert (compensated.side, compensated.invoice_id, compensated.reference) == ("customer", "inv-1", "INV-1")
    assert compensated.code == "CUTOFF_INVOICE_ALREADY_LINKED"
    assert [p.invoice_id for p in result.posted] == ["inv-2"]
    assert writer.anchored == [("customer", "inv-2")]
    rows = await writer.rows()
    assert rows[compensated.entry_id]["status"] == "reversed"
    storno = rows[compensated.storno_entry_id]
    assert (storno["reverses_id"], storno["entry_date"]) == (compensated.entry_id, "2026-12-31")

  async def test_treats_a_marker_guard_refusal_the_same_way(self, writer: Writer) -> None:
    writer.links = [RuntimeError("kontantmetod per-invoice carry must hold its 151x debit leg")]
    result = await writer.post([plan("inv-1")])
    assert result.posted == []
    [compensated] = result.compensated
    assert (await writer.rows())[compensated.storno_entry_id]["reverses_id"] == compensated.entry_id

  async def test_stops_naming_every_posted_id_when_a_carry_cannot_be_linked_nor_stornoed(self, writer: Writer) -> None:
    writer.links = [{"ok": True}, ALREADY_LINKED]
    writer.spy("reverse_entry", fail_all=RuntimeError("period locked"))
    with pytest.raises(cutoff.KontantmetodCutoffPartialError) as raised:
      await writer.post([plan("inv-1"), plan("inv-2"), plan("inv-3")])
    first, second = (link["journal_entry_id"] for link in writer.linked)
    assert raised.value.posted_ids == {"carry_inv-1": first, "carry_inv-2": second}
    assert len(writer.created.calls) == 2

  async def test_is_resumable_a_posting_failure_mid_run_keeps_what_posted_and_reports_it(self, writer: Writer) -> None:
    writer.spy("create_journal_entry", fail={2: RuntimeError("period locked")})
    with pytest.raises(cutoff.KontantmetodCutoffPartialError) as raised:
      await writer.post([plan("inv-1"), plan("inv-2")])
    [link] = writer.linked
    assert raised.value.posted_ids == {"carry_inv-1": link["journal_entry_id"]}
    assert (await writer.rows())[link["journal_entry_id"]]["status"] == "posted"

  async def test_rethrows_the_original_error_when_nothing_has_posted_yet(self, writer: Writer) -> None:
    refused = RuntimeError("period locked")
    writer.spy("create_journal_entry", fail_all=refused)
    with pytest.raises(RuntimeError, match="period locked") as raised:
      await writer.post([plan("inv-1")])
    assert raised.value is refused

  async def test_posts_at_most_one_chunk_per_call_and_reports_what_remains(self, writer: Writer, monkeypatch: pytest.MonkeyPatch) -> None:
    result = await writer.post([plan(f"inv-{i + 1}") for i in range(5)], chunk_size=2)
    assert [p.invoice_id for p in result.posted] == ["inv-1", "inv-2"]
    assert result.remaining == 3

    # The chunk is capped, whatever the caller asks for. The posting itself is faked: only the count is under test.
    async def create(*_: Any, **__: Any) -> dict[str, Any]:
      return {"id": "je"}

    monkeypatch.setattr(engine, "create_journal_entry", create)
    capped = await writer.post([plan(f"x-{i}") for i in range(cutoff.KONTANTMETOD_CUTOFF_CHUNK_SIZE + 3)], chunk_size=1000)
    assert len(capped.posted) == cutoff.KONTANTMETOD_CUTOFF_CHUNK_SIZE
    assert capped.remaining == 3

  async def test_posts_nothing_at_all_when_there_is_nothing_to_carry(self, writer: Writer) -> None:
    assert asdict(await writer.post([])) == {"posted": [], "compensated": [], "corrected": [], "correction_failed": [], "remaining": 0}
    assert writer.created.calls == []

  async def test_posts_a_manual_plan_through_the_engine_and_links_it_like_any_carry(self, writer: Writer) -> None:
    manual = cutoff.build_kontantmetod_manual_carry_plan(manual_target(), MANUAL_LINES)
    result = await writer.post([manual])
    [posted] = result.posted
    assert (posted.side, posted.invoice_id, posted.reference) == ("customer", "inv-1", "F-1")
    [call] = writer.created.calls
    period = str(writer.s.fiscal_period_id)
    assert (call[3]["entry_date"], call[3]["source_type"], call[3]["source_id"], call[3]["lines"]) == ("2026-12-31", "year_end", period, manual.lines)
    [link] = writer.linked
    assert (link["journal_entry_id"], link["invoice_id"], link["supplier_invoice_id"]) == (posted.entry_id, "inv-1", None)


class TestCorrectingPaymentsBookedBeforeTheCutOff:
  """E is the kontantmetod cash verifikat of 2027-01-14, C the carry, K the rättelse."""

  async def cash(self, writer: Writer) -> str:
    # The carry becomes A41.
    await writer.continue_series_after(40)
    return await writer.book(1, date(2027, 1, 14), E_CUSTOMER)

  def item(self, entry_id: str, **over: Any) -> Any:
    return cutoff.PaidBeforePosting(
      **{
        "side": "customer",
        "invoice_id": "inv-1",
        "reference": "INV-1",
        "entry_id": entry_id,
        "entry_date": "2027-01-14",
        "payment_row_id": "pay-1",
        "payment_amount": 1250,
        "carry_entry_id": None,
        **over,
      }
    )

  async def test_corrects_e_with_correct_entry_on_its_own_date_after_the_carry_posted(self, writer: Writer) -> None:
    cash = await self.cash(writer)
    result = await writer.post([plan("inv-1")], paid_before_posting=[self.item(cash)])
    assert [p.invoice_id for p in result.posted] == ["inv-1"]
    assert [asdict(c) for c in result.corrected] == [
      {"side": "customer", "invoice_id": "inv-1", "reference": "INV-1", "entry_id": cash, "storno_entry_id": "storno-e", "correction_entry_id": "k-1"}
    ]
    assert result.correction_failed == []
    [(args, options)] = writer.corrections
    assert args[1:4] == (writer.s.company_id, writer.s.user_id, cash)
    assert shape(args[4]) == [("1510", 0, 1250), ("1930", 1250, 0)]
    # No date override: the storno and the rättelse keep E's date.
    assert options.get("new_entry_date") is None
    # The carry's own voucher in the text: it had posted.
    assert options["description"] == cutoff.paid_before_posting_correction_description("A41")
    # A right booking moved to its clearing account rejects no learned template (crm#1858).
    assert options["keep_learned_templates"] is True
    assert (options["preloaded_original"]["id"], options["preloaded_original"]["status"]) == (cash, "posted")

  async def test_leaves_the_correction_for_a_later_run_when_the_invoice_was_not_carried_in_this_one(self, writer: Writer) -> None:
    cash = await self.cash(writer)
    writer.links = [ALREADY_LINKED]
    compensated = await writer.post([plan("inv-1")], paid_before_posting=[self.item(cash)])
    assert len(compensated.compensated) == 1
    assert writer.corrections == []
    # Beyond the chunk: not carried yet either.
    beyond = await writer.post([plan("inv-0"), plan("inv-1")], paid_before_posting=[self.item(cash)], chunk_size=1)
    assert beyond.remaining == 1
    assert writer.corrections == []

  async def test_reports_a_failed_correction_and_keeps_the_carry_a_re_run_performs_only_the_correction(self, writer: Writer) -> None:
    cash = await self.cash(writer)
    refused = RuntimeError("period locked")
    refused.code = "PERIOD_LOCKED"  # type: ignore[attr-defined]
    writer.refuse_correction = refused
    first = await writer.post([plan("inv-1")], paid_before_posting=[self.item(cash)])
    [posted] = first.posted
    assert (posted.invoice_id, first.corrected) == ("inv-1", [])
    assert [asdict(f) for f in first.correction_failed] == [
      {"side": "customer", "invoice_id": "inv-1", "reference": "INV-1", "entry_id": cash, "code": "PERIOD_LOCKED", "message": "period locked"}
    ]
    # The resume: the invoice is linked now (no plan), E still posted.
    writer.refuse_correction = None
    rerun = await writer.post([], paid_before_posting=[self.item(cash, carry_entry_id=posted.entry_id)])
    assert len(writer.created.calls) == 1
    assert [c.correction_entry_id for c in rerun.corrected] == ["k-1"]

  async def test_skips_a_cash_verifikat_that_is_no_longer_posted(self, writer: Writer) -> None:
    # Already corrected.
    cash = await self.cash(writer)
    carry = await writer.book(2, date(2026, 12, 31), C_CUSTOMER)
    await writer.replica(
      "INSERT INTO voucher_sequences (company_id, user_id, fiscal_period_id, voucher_series, last_number) VALUES (:c, :u, :p, 'A', 5)",
      c=writer.s.company_id,
      u=writer.s.user_id,
      p=writer.fp2,
    )
    await writer.reversed.real(writer.session, writer.s.company_id, writer.s.user_id, cash)
    result = await writer.post([], paid_before_posting=[self.item(cash, carry_entry_id=carry)])
    assert writer.corrections == []
    assert (result.corrected, result.correction_failed) == ([], [])

  async def test_corrects_a_supplier_payment_and_an_fx_customer_payment(self, writer: Writer) -> None:
    supplier = self.item(
      await writer.book(1, date(2027, 1, 20), E_SUPPLIER),
      side="supplier",
      invoice_id="si-1",
      reference="L-1",
      entry_date="2027-01-20",
      payment_row_id="sp-1",
      payment_amount=500,
      carry_entry_id=await writer.book(7, date(2026, 12, 31), C_SUPPLIER),
    )
    fx_carry = [dr("1510", 1375, currency="EUR", amount_in_currency=125), cr("3001", 1100), cr("2611", 275)]
    fx = self.item(
      await writer.book(2, date(2027, 1, 14), [dr("1930", 1400), cr("3001", 1120), cr("2611", 280)]),
      payment_amount=125,
      carry_entry_id=await writer.book(8, date(2026, 12, 31), fx_carry),
    )
    await writer.post([], paid_before_posting=[supplier, fx])
    assert [shape(args[4]) for args, _ in writer.corrections] == [
      [("1930", 0, 500), ("2440", 500, 0)],
      [("1510", 0, 1375), ("1930", 1400, 0), ("3960", 0, 25)],
    ]
