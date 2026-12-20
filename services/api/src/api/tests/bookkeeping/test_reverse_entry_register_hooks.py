"""lib/bookkeeping/__tests__/reverse-entry-register-hooks.test.ts (new at f55bc8614): reverse_entry with the real
reversal hooks of the registers a plain storno used to leave behind (api.common.composition.reversal_hooks).

- A generic storno (Vänd, v1 reverse, MCP, the bank row's Ångra) of a supplier invoice registration whose invoice is
  unpaid posts and puts the invoice back to not booked; with a payment, or while the invoice is credited, it is refused
  before anything is written. The create flow's undo of a registration the invoice never pointed at passes.
- Ångra kreditering and a failed credit storno the credit note's verifikat: no supplier invoice hook runs.
- A generic storno of a sent, paid, credited or written-off customer invoice's verifikat is refused; of a draft one's it
  passes; the undo of a credit and of a kundförlust run no customer invoice hook.
- A generic storno of a booked run's verifikat, and of a standing expense claim's, is refused; Korrigera lönekörning's
  own (salary_run_correction) and Ta bort's own (expense_claim_removal) pass.
- The storno of a correction of any of these refuses and mirrors as the storno of the verifikat it corrects, on the
  records the rättelse moved to the correction, and every module flow that reverses a correction on purpose passes.

On real Postgres: the register rows are read back instead of the recorded writes, and "the claim is not read" is read
from the statements sent. A case that reaches a check whose owner module has not landed waits for that stub.
"""

import re
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.tests.bookkeeping.reverse_entry_harness import Reversal, insert_entry, make_reversal, replica
from api.tests.fixtures.pg import scalar
from api.tests.port_manifest import behind_pin
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ENGINE_HEAD = behind_pin("files", "src/lib/bookkeeping/engine.ts", "reverseEntry's storno options and REVERSAL_HOOKS")
# The payment hook hands a correction's storno to payment-sync with {requirePaymentRow: true}.
PAYMENT_SYNC_HEAD = behind_pin("files", "src/lib/bookkeeping/payment-sync.ts", "syncInvoiceStatusFromPaymentEntry's requirePaymentRow")
REGISTRATION = pytest.mark.needs_stub("api.supplier_invoices.registration_reversal.assert_supplier_invoice_registration_reversible")
INVOICE_VERIFIKAT = pytest.mark.needs_stub("api.invoices.invoice_verifikat_reversal.assert_invoice_verifikat_reversible")
CUSTOMER_LOSS = pytest.mark.needs_stub("api.invoices.customer_loss_reversal.assert_customer_loss_reversible")
SALARY_RUN = pytest.mark.needs_stub("api.salary.run_verifikat_reversal.assert_salary_run_verifikat_reversible")
EXPENSE_CLAIM = pytest.mark.needs_stub("api.expenses.claim_verifikat_reversal.assert_expense_claim_verifikat_reversible")


class Register:
  """The company's register rows, and one posted verifikat that is either booked from a record itself ("original") or
  the correction of the reversed verifikat that was ("correction")."""

  def __init__(self, rec: Reversal, statements: list[str]) -> None:
    self.rec, self.session, self.s, self.statements = rec, rec.session, rec.s, statements
    self.original_id = ""
    self.entry_id = ""

  async def booked(self, source_type: str, source_id: str | None = None) -> str:
    """entry-1 of the TS: booked as `source_type` from the record."""
    self.entry_id = await insert_entry(self.session, self.s, source_type, source_id=source_id or str(uuid4()), lines=(("4010", 100, 0), ("2440", 0, 100)))
    return self.entry_id

  async def corrected(self, root_type: str, root_source_id: str | None = None, *, root_status: str = "reversed", reverses_id: str | None = None) -> str:
    """entry-1 as a correction (source_type 'correction', no source_id) of orig-1, the verifikat of `root_type`. The
    rättelse moved the records orig-1 booked to it, so the rows a test inserts name the correction."""
    self.original_id = await insert_entry(
      self.session, self.s, root_type, number=3, source_id=root_source_id or str(uuid4()), status=root_status, reverses_id=reverses_id
    )
    self.entry_id = await insert_entry(self.session, self.s, "correction", correction_of_id=self.original_id, lines=(("4010", 100, 0), ("2440", 0, 100)))
    return self.entry_id

  async def book(self, how: str, source_type: str, source_id: str) -> str:
    return await (self.booked if how == "original" else self.corrected)(source_type, source_id)

  async def supplier_invoice(self, invoice_id: str, *, registration: str | None, status: str = "approved", **cols: Any) -> None:
    supplier = await scalar(
      self.session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev AB') RETURNING id", u=self.s.user_id, c=self.s.company_id
    )
    await replica(
      self.session,
      """
        INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status,
                                       total, paid_amount, is_credit_note, registration_journal_entry_id)
        VALUES (:id, :u, :c, :sup, 1, 'L-1', DATE '2026-03-01', DATE '2026-04-01', :status, 100, :paid, :credit, :je)
      """,
      id=invoice_id,
      u=self.s.user_id,
      c=self.s.company_id,
      sup=supplier,
      status=status,
      paid=cols.get("paid_amount", 0),
      credit=cols.get("is_credit_note", False),
      je=registration,
    )

  async def supplier_payment(self, invoice_id: str) -> None:
    await replica(
      self.session,
      "INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount)" + " VALUES (:u, :c, :si, DATE '2026-03-10', 50)",
      u=self.s.user_id,
      c=self.s.company_id,
      si=invoice_id,
    )

  async def registration_of(self, invoice_id: str) -> str | None:
    return await scalar(self.session, "SELECT registration_journal_entry_id::text FROM supplier_invoices WHERE id = CAST(:id AS uuid)", id=invoice_id)

  async def invoice(self, invoice_id: str, *, status: str, voucher: str | None, total: int = 100, paid_amount: int = 0) -> None:
    customer = await scalar(
      self.session, "INSERT INTO customers (user_id, company_id, name) VALUES (:u, :c, 'Kund AB') RETURNING id", u=self.s.user_id, c=self.s.company_id
    )
    await replica(
      self.session,
      """
        INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, total, paid_amount, remaining_amount,
                              journal_entry_id)
        VALUES (:id, :u, :c, :cu, 'F-1', DATE '2026-03-01', DATE '2099-12-31', :status, :total, :paid, CAST(:total AS numeric) - :paid, :je)
      """,
      id=invoice_id,
      u=self.s.user_id,
      c=self.s.company_id,
      cu=customer,
      status=status,
      total=total,
      paid=paid_amount,
      je=voucher,
    )

  async def salary_run(self, run_id: str, *, status: str, salary_entry: str) -> None:
    await replica(
      self.session,
      """
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, salary_entry_id)
        VALUES (:id, :c, :u, 2026, 3, DATE '2026-03-25', :status, :je)
      """,
      id=run_id,
      c=self.s.company_id,
      u=self.s.user_id,
      status=status,
      je=salary_entry,
    )

  async def expense_claim(self, claim_id: str, *, status: str, voucher: str) -> None:
    await replica(
      self.session,
      """
        INSERT INTO expense_claims (id, user_id, company_id, journal_entry_id, status, payout_batch_id, description, expense_date, amount_sek,
                                    claimant_name, expense_account)
        VALUES (:id, :u, :c, :je, :status, CASE WHEN :status = 'paid' THEN gen_random_uuid() END, 'Taxi', DATE '2026-03-01', 100, 'Anna', '5800')
      """,
      id=claim_id,
      u=self.s.user_id,
      c=self.s.company_id,
      je=voucher,
      status=status,
    )

  async def rows(self) -> list[Any]:
    """The register rows a storno could move, as they stand."""
    found: list[Any] = []
    for table in ("supplier_invoices", "supplier_invoice_payments", "invoices", "invoice_payments", "salary_runs", "expense_claims"):
      result = await self.session.execute(
        text(f"SELECT '{table}' AS of, to_jsonb(t) AS row FROM {table} t WHERE company_id = :c ORDER BY id"), {"c": self.s.company_id}
      )
      found += [tuple(r) for r in result]
    return found

  async def reverse(self, **options: Any) -> None:
    """The storno posts."""
    self.statements.clear()
    storno = await self.rec.run(self.entry_id, **options)
    self.ran = list(self.statements)
    assert storno["status"] == "posted"
    assert await self.rec.state() == "reversed/posted"

  async def assert_passes_untouched(self, **options: Any) -> None:
    """The storno posts and no register row moves."""
    before = await self.rows()
    await self.reverse(**options)
    assert await self.rows() == before

  async def assert_refused(self, error: str, code: str) -> Exception:
    """Refused with that error class and code, before anything is written."""
    before = await self.rows()
    with pytest.raises(Exception) as refusal:
      await self.rec.run(self.entry_id)
    assert (type(refusal.value).__name__, getattr(refusal.value, "code", None)) == (error, code)
    await self.rec.assert_nothing_written()
    assert await self.rows() == before
    return refusal.value

  def read(self, *tables: str) -> list[str]:
    """Which of the tables the last reverse() named in a statement of its own."""
    return [t for t in tables if any(re.search(rf"\b(FROM|JOIN|UPDATE)\s+{t}\b", sql, re.IGNORECASE) for sql in self.ran)]


@pytest_asyncio.fixture
async def reg(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Any:
  statements: list[str] = []

  def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
    del conn, cursor, args
    statements.append(statement)

  connection = (await session.connection()).sync_connection
  event.listen(connection, "before_cursor_execute", record)
  yield Register(await make_reversal(session, monkeypatch, spy_hooks=False), statements)
  event.remove(connection, "before_cursor_execute", record)


@pytest.fixture
def record_id() -> Iterator[str]:
  """The register row's id, which the verifikat's source_id names."""
  yield str(uuid4())


BOTH = pytest.mark.parametrize("how", ["original", "correction"])
"""The same case twice in the TS file: on the verifikat itself, and on the storno of its correction."""


class TestASupplierInvoiceRegistrationVerifikat:
  @REGISTRATION
  @BOTH
  async def test_generic_storno_of_an_unpaid_invoice_posts_and_the_invoice_reads_not_booked(self, reg: Register, record_id: str, how: str) -> None:
    entry_id = await reg.book(how, "supplier_invoice_registered", record_id)
    await reg.supplier_invoice(record_id, registration=entry_id)
    await reg.reverse()
    assert await reg.registration_of(record_id) is None

  @REGISTRATION
  @BOTH
  async def test_generic_storno_while_the_invoice_has_a_payment_is_refused(self, reg: Register, record_id: str, how: str) -> None:
    entry_id = await reg.book(how, "supplier_invoice_registered", record_id)
    await reg.supplier_invoice(record_id, registration=entry_id, status="partially_paid")
    await reg.supplier_payment(record_id)
    await reg.assert_refused("SupplierInvoiceRegistrationHasPaymentsError", "SI_REGISTRATION_STORNO_HAS_PAYMENTS")

  @REGISTRATION
  @BOTH
  async def test_generic_storno_while_the_invoice_is_credited_is_refused(self, reg: Register, record_id: str, how: str) -> None:
    entry_id = await reg.book(how, "supplier_invoice_registered", record_id)
    await reg.supplier_invoice(record_id, registration=entry_id, status="credited", is_credit_note=False)
    await reg.assert_refused("SupplierInvoiceRegistrationCreditedError", "SI_REGISTRATION_STORNO_CREDITED")

  @REGISTRATION
  async def test_the_create_flow_undoing_a_failed_registration_passes_and_no_invoice_moves(self, reg: Register, record_id: str) -> None:
    """undoFailedRegistration (lib/supplier-invoices/create.ts) stornos the registration before the link was written,
    or after the link failed: the invoice never pointed at it."""
    await reg.booked("supplier_invoice_registered", record_id)
    await reg.supplier_invoice(record_id, registration=None, status="registered")
    await reg.assert_passes_untouched()

  @REGISTRATION
  async def test_a_correction_no_invoice_points_at_passes_and_no_invoice_moves(self, reg: Register, record_id: str) -> None:
    """The pointer stayed on the original."""
    await reg.corrected("supplier_invoice_registered", record_id)
    await reg.supplier_invoice(record_id, registration=reg.original_id, status="partially_paid", paid_amount=50)
    await reg.assert_passes_untouched()

  @BOTH
  async def test_a_credit_note_verifikat_runs_no_supplier_invoice_hook(self, reg: Register, record_id: str, how: str) -> None:
    """Ångra kreditering, or a failed credit (supplier_credit_note)."""
    entry_id = await reg.book(how, "supplier_credit_note", record_id)
    await reg.supplier_invoice(record_id, registration=entry_id, status="credited", is_credit_note=how == "correction")
    await reg.assert_passes_untouched()
    assert reg.read("supplier_invoices", "supplier_invoice_payments") == []


class TestACustomerInvoiceVerifikat:
  @INVOICE_VERIFIKAT
  @BOTH
  @pytest.mark.parametrize("status", ["sent", "paid"])
  async def test_generic_storno_of_an_issued_invoices_is_refused(self, reg: Register, record_id: str, status: str, how: str) -> None:
    await reg.invoice(record_id, status=status, voucher=await reg.book(how, "invoice_created", record_id))
    await reg.assert_refused("IssuedInvoiceStornoError", "INVOICE_STORNO_ISSUED")

  @INVOICE_VERIFIKAT
  @BOTH
  @pytest.mark.parametrize("status", ["credited", "written_off"])
  async def test_generic_storno_of_a_withdrawn_invoices_is_refused(self, reg: Register, record_id: str, status: str, how: str) -> None:
    await reg.invoice(record_id, status=status, voucher=await reg.book(how, "invoice_created", record_id))
    await reg.assert_refused("WithdrawnInvoiceStornoError", "INVOICE_STORNO_WITHDRAWN")

  @INVOICE_VERIFIKAT
  @BOTH
  async def test_generic_storno_of_a_draft_invoices_passes_and_the_invoice_is_not_written(self, reg: Register, record_id: str, how: str) -> None:
    """Postgres refuses a draft that names a verifikat (invoices_draft_has_no_verifikat): only the source_id does."""
    await reg.book(how, "invoice_created", record_id)
    await reg.invoice(record_id, status="draft", voucher=None)
    await reg.assert_passes_untouched()

  @pytest.mark.parametrize(("source_type", "status"), [("credit_note", "credited"), pytest.param("customer_loss", "written_off", marks=CUSTOMER_LOSS)])
  async def test_the_undo_of_a_credit_or_a_kundforlust_does_not_read_the_invoice(self, reg: Register, record_id: str, source_type: str, status: str) -> None:
    """Ångra kreditering reverses the credit note's verifikat; a kundförlust is undone by the storno of its own
    verifikat, whose hook reads invoice_write_offs, empty here."""
    await reg.invoice(record_id, status=status, voucher=await reg.booked(source_type, record_id))
    await reg.assert_passes_untouched()
    assert reg.read("invoices") == []


class TestASalaryRunVerifikat:
  @SALARY_RUN
  async def test_generic_storno_of_a_booked_runs_is_refused(self, reg: Register, record_id: str) -> None:
    await reg.salary_run(record_id, status="booked", salary_entry=await reg.booked("salary_payment", record_id))
    await reg.assert_refused("BookedSalaryRunStornoError", "SALARY_RUN_STORNO_BOOKED")

  @ENGINE_HEAD
  async def test_korrigera_lonekorning_passes_and_the_run_is_not_read(self, reg: Register, record_id: str) -> None:
    await reg.salary_run(record_id, status="booked", salary_entry=await reg.booked("salary_payment", record_id))
    await reg.assert_passes_untouched(salary_run_correction=True)
    assert reg.read("salary_runs") == []

  @SALARY_RUN
  async def test_a_stray_voucher_of_an_interrupted_booking_passes(self, reg: Register, record_id: str) -> None:
    """The run is still paid."""
    await reg.salary_run(record_id, status="paid", salary_entry=await reg.booked("salary_payment", record_id))
    await reg.assert_passes_untouched()
    assert reg.read("salary_runs") == ["salary_runs"]


class TestAnExpenseClaimVerifikat:
  @EXPENSE_CLAIM
  @BOTH
  @pytest.mark.parametrize(
    ("status", "error", "code"),
    [
      # Names Ta bort.
      ("registered", "RegisteredExpenseClaimStornoError", "EXPENSE_CLAIM_STORNO_REGISTERED"),
      # Names Rätta.
      ("paid", "PaidExpenseClaimStornoError", "EXPENSE_CLAIM_STORNO_PAID"),
    ],
  )
  async def test_generic_storno_of_a_standing_claims_is_refused(self, reg: Register, record_id: str, status: str, error: str, code: str, how: str) -> None:
    await reg.expense_claim(record_id, status=status, voucher=await reg.book(how, "expense_claim", record_id))
    await reg.assert_refused(error, code)

  @ENGINE_HEAD
  @BOTH
  async def test_ta_bort_on_the_claim_passes_and_the_claim_is_not_read(self, reg: Register, record_id: str, how: str) -> None:
    await reg.expense_claim(record_id, status="registered", voucher=await reg.book(how, "expense_claim", record_id))
    await reg.assert_passes_untouched(expense_claim_removal=True)
    assert reg.read("expense_claims", "salary_line_items") == []

  @EXPENSE_CLAIM
  async def test_a_verifikat_no_claim_points_at_passes(self, reg: Register, record_id: str) -> None:
    """Its claim points at a correction."""
    await reg.booked("expense_claim", record_id)
    correction = await insert_entry(reg.session, reg.s, "correction", number=8)
    await reg.expense_claim(record_id, status="registered", voucher=correction)
    await reg.assert_passes_untouched()
    assert reg.read("expense_claims", "salary_line_items") == ["expense_claims"]


class TestTheStornoOfACorrectionOfAPaymentVerifikat:
  @staticmethod
  async def paid_invoice(reg: Register, invoice_id: str, *, payment_names: str, source: str = "manual") -> None:
    await reg.corrected("invoice_paid", invoice_id)
    await reg.invoice(invoice_id, status="paid", voucher=None, total=1000, paid_amount=1000)
    await replica(
      reg.session,
      "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id, source)"
      + " VALUES (:u, :c, :i, DATE '2026-03-10', 1000, :je, :source)",
      u=reg.s.user_id,
      c=reg.s.company_id,
      i=invoice_id,
      je=getattr(reg, payment_names),
      source=source,
    )

  @ENGINE_HEAD
  @PAYMENT_SYNC_HEAD
  async def test_the_invoice_the_original_paid_is_reopened_and_the_payment_row_that_followed_the_correction_goes(self, reg: Register, record_id: str) -> None:
    await self.paid_invoice(reg, record_id, payment_names="entry_id")
    await reg.reverse()
    invoice = (
      (await reg.session.execute(text("SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = CAST(:id AS uuid)"), {"id": record_id}))
      .mappings()
      .one()
    )
    assert dict(invoice) == {"status": "sent", "paid_amount": 0, "remaining_amount": 1000}
    assert await scalar(reg.session, "SELECT count(*) FROM invoice_payments WHERE company_id = :c", c=reg.s.company_id) == 0

  async def test_a_payment_row_left_on_the_reversed_original_reverts_nothing(self, reg: Register, record_id: str) -> None:
    """The payment did not follow."""
    await self.paid_invoice(reg, record_id, payment_names="original_id")
    await reg.assert_passes_untouched()

  @ENGINE_HEAD
  async def test_a_payment_the_collections_provider_collected_carried_by_the_correction_is_refused(self, reg: Register, record_id: str) -> None:
    await self.paid_invoice(reg, record_id, payment_names="entry_id", source="collections")
    await reg.assert_refused("CannotReverseCollectedPaymentError", "CANNOT_REVERSE_COLLECTED_PAYMENT")


class TestTheStornoOfACorrectionOfABookedSalaryRunsVerifikat:
  @SALARY_RUN
  async def test_refused_when_the_run_names_the_reversed_verifikat_the_correction_corrects(self, reg: Register, record_id: str) -> None:
    await reg.corrected("salary_payment", record_id)
    await reg.salary_run(record_id, status="booked", salary_entry=reg.original_id)
    refusal = await reg.assert_refused("BookedSalaryRunStornoError", "SALARY_RUN_STORNO_BOOKED")
    assert getattr(refusal, "salaryRunId", None) == record_id

  @SALARY_RUN
  async def test_a_correction_moved_out_of_a_locked_year_passes(self, reg: Register, record_id: str) -> None:
    """The corrected verifikat is still posted."""
    await reg.corrected("salary_payment", record_id, root_status="posted")
    await reg.salary_run(record_id, status="booked", salary_entry=reg.original_id)
    await reg.assert_passes_untouched()

  @SALARY_RUN
  async def test_a_run_that_is_not_booked_passes(self, reg: Register, record_id: str) -> None:
    await reg.corrected("salary_payment", record_id)
    await reg.salary_run(record_id, status="corrected", salary_entry=reg.original_id)
    await reg.assert_passes_untouched()


class TestLeftOffForACorrection:
  """The record stays on the verifikat the correction corrects."""

  @pytest.mark.parametrize("root_type", ["tax_account", "system", "opening_balance", "year_end"])
  async def test_the_engine_leaves_the_linked_record_alone(self, reg: Register, root_type: str) -> None:
    """skattekonto_transactions, fiscal_periods and depreciation_schedules rows naming the correction keep doing so."""
    entry_id = await reg.corrected(root_type)
    await reg.rec.run_linked(entry_id)
    assert [step for step in reg.rec.trace if step.startswith("release ")] == []
    assert await reg.rec.state() == "reversed/posted"

  async def test_a_correction_of_a_storno_runs_no_rule_of_what_the_storno_reversed(self, reg: Register, record_id: str) -> None:
    reversed_by_root = await insert_entry(reg.session, reg.s, "invoice_created", number=2, source_id=record_id, status="reversed")
    entry_id = await reg.corrected("storno", record_id, reverses_id=reversed_by_root)
    await reg.invoice(record_id, status="sent", voucher=entry_id)
    await reg.assert_passes_untouched()
    assert reg.read("invoices") == []


class TestModuleFlowsThatReverseACorrectionOnPurpose:
  """Each with the option it passes and the verifikat its correction corrects. Ta bort on an utlägg is the correction
  case of test_ta_bort_on_the_claim..., the supplier credit note that of test_a_credit_note_verifikat..."""

  @ENGINE_HEAD
  async def test_korrigera_lonekorning_stornos_the_posted_rattelse_of_a_run_verifikat(self, reg: Register, record_id: str) -> None:
    await reg.corrected("salary_payment", record_id)
    await reg.salary_run(record_id, status="booked", salary_entry=reg.original_id)
    await reg.assert_passes_untouched(salary_run_correction=True)

  async def test_angra_kreditering_stornos_the_credit_notes_corrected_verifikat(self, reg: Register, record_id: str) -> None:
    await reg.invoice(record_id, status="sent", voucher=await reg.corrected("credit_note", record_id))
    await reg.assert_passes_untouched()
    assert reg.read("invoices") == []

  async def test_a_credits_periodisering_stornos_the_corrected_months_dissolution(self, reg: Register) -> None:
    await reg.corrected("accrual")
    await reg.reverse()
    assert reg.read("accrual_schedule_installments") == []

  async def test_angra_on_a_bank_row_booked_from_it_stornos_the_rows_corrected_verifikat(self, reg: Register) -> None:
    await reg.corrected("bank_transaction")
    await reg.reverse()
    assert reg.read("invoices", "supplier_invoices") == []
