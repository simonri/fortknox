"""Port of src/extensions/general/arcim-migration/lib/__tests__/deduction-backfill.test.ts (16 cases): the post-migration
ROT/RUT step. The TS queued every table's rows; here the source records, jobs, consents, invoices and vouchers are real,
and only what the TS injected is replaced: the connection, Visma's answers and the writes. The last class runs the real
writes too."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.service import TargetPeriodLockedError
from api.invoices import migrated_deduction_apply
from api.invoices.migrated_deduction_apply import DeductionApplied, DeductionFailed, DeductionRefused
from api.migration_providers import consent_resolution, deduction_backfill, provider_data_fetcher
from api.migration_providers.deduction_backfill import DeductionBackfillContext, run_deduction_backfill
from api.migration_providers.provider_errors import ProviderCallError
from api.migration_providers.visma_client import VismaApiError
from api.settings import settings
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_posted_journal_entry, seed_company
from api.tests.import_export.arcim import Fake, Fakes, insert_consent, insert_row
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-14"
ACCOUNT_KEY = "5566778899"
BUYER = "19121212-1212"
"""A Luhn-valid test personnummer."""
RUT_OPEN = {"kind": "rut", "amount": Decimal(3750), "buyers": [{"personnummer": BUYER, "amount": Decimal(3750)}], "providerState": "open"}
CONNECTION = {"consent": {"org_number": "556677-8899"}, "accessToken": "token", "providerCompanyId": "visma-company"}
OTHER_CONNECTION = {**CONNECTION, "consent": {"org_number": "559999-0000"}}
OK_APPLY = DeductionApplied(applied=True, status="sent", remaining_amount=Decimal(6250), journal_entry_id="je-1")
OK_STATUS = DeductionApplied(applied=True, status="partially_paid", remaining_amount=Decimal(9000), journal_entry_id=None)


@dataclass(frozen=True)
class Fixture:
  source_id: str
  number: str
  status: str = "sent"
  paid: int = 0
  deduction_total: int | None = None
  deduction: dict[str, Any] | None = None
  """The provider's deduction; None: the invoice carries none."""


# A: buyer paid nothing, RUT 3 750 open at Visma: apply, status unchanged.
# B: no deduction, part paid at sent: the status repair only.
# C: no deduction, nothing paid: skip.
# D: buyer paid 1 000 of their 6 250, RUT 3 750 open: apply, partially_paid.
A = Fixture("visma-A", "1001", deduction=RUT_OPEN)
B = Fixture("visma-B", "1002", paid=1000)
C = Fixture("visma-C", "1003")
D = Fixture("visma-D", "1004", paid=1000, deduction=RUT_OPEN)
E = Fixture("visma-E", "1005", status="paid", paid=6250, deduction_total=3750, deduction={**RUT_OPEN, "providerState": "requested"})


def detail(f: Fixture) -> dict[str, Any]:
  sek = "SEK"
  dto = {
    "id": f.source_id,
    "invoiceNumber": f.number,
    "issueDate": "2026-08-28",
    "currencyCode": sek,
    "status": "sent",
    "supplier": {"name": "", "identifications": []},
    "customer": {"name": "Privatkund", "identifications": []},
    "lines": [
      {
        "id": "1",
        "lineExtensionAmount": {"value": Decimal(6000), "currencyCode": sek},
        "householdWork": {"workType": "STAD", "providerWorkType": "9", "hours": Decimal(12)},
      },
      {"id": "2", "lineExtensionAmount": {"value": Decimal(2000), "currencyCode": sek}},
    ],
    "legalMonetaryTotal": {"payableAmount": {"value": Decimal(10000), "currencyCode": sek}},
    "paymentStatus": {"paid": False, "balance": {"value": Decimal(10000 - f.paid), "currencyCode": sek}, "source": "enum"},
  }
  return dto | ({"householdDeduction": f.deduction} if f.deduction else {})


class Backfill:
  """A company migrated from Visma, and what its run is given."""

  def __init__(self, session: AsyncSession, s: Seeded, fakes: Fakes) -> None:
    self.session, self.s = session, s
    self.invoices: dict[str, UUID] = {}
    self.provider: dict[str, Any] = {}
    """What Visma answers for a source id; an exception is raised."""
    self.resolve = fakes.patch(consent_resolution, "resolve_consent", CONNECTION)
    self.fetch = fakes.patch(provider_data_fetcher, "fetch_invoice_completion_detail", lambda _p, _t, _c, source: self._answer(source["id"]))
    self.fakes = fakes
    self.logs: list[Any] = []

  def _answer(self, source_id: str) -> Any:
    answer = self.provider[source_id]
    if isinstance(answer, Exception):
      raise answer
    return answer

  def fake_writes(self) -> tuple[Fake, Fake, Fake]:
    return (
      self.fakes.patch(migrated_deduction_apply, "ensure_deduction_accounts", True),
      self.fakes.patch(migrated_deduction_apply, "apply_migrated_deduction", OK_APPLY),
      self.fakes.patch(migrated_deduction_apply, "repair_migrated_invoice_status", OK_STATUS),
    )

  async def seed(self, *fixtures: Fixture, consent: bool = True) -> str | None:
    """The invoices as the import left them, in an order that is not the run's; the consent's id."""
    customer = await insert_customer(self.session, self.s.company_id, self.s.user_id, "Privatkund", customer_type="individual")
    for f in reversed(fixtures):
      invoice_id = await insert_invoice(
        self.session,
        self.s.company_id,
        self.s.user_id,
        status=f.status,
        invoice_number=f.number,
        customer_id=customer,
        invoice_date=date(2026, 8, 28),
        due_date=date(2026, 9, 27),
        currency="SEK",
        subtotal=Decimal(8000),
        vat_amount=Decimal(2000),
        total=Decimal(10000),
        paid_amount=Decimal(f.paid),
        remaining_amount=Decimal(10000 - f.paid - (f.deduction_total or 0)),
        deduction_total=f.deduction_total or 0,
      )
      work = {"description": "Städning", "quantity": 12, "unit": "tim", "unit_price": 500, "line_total": 6000, "vat_rate": 25, "vat_amount": 1500}
      material = {"description": "Material", "quantity": 1, "unit": "st", "unit_price": 2000, "line_total": 2000, "vat_rate": 25, "vat_amount": 500}
      deduction = {"deduction_type": "rut", "deduction_amount": 3750, "labor_hours": 12, "work_type": "STAD"} if f.deduction_total else {}
      await insert_items(self.session, invoice_id, [work | deduction, material])
      await self.source_record(f.source_id, invoice_id)
      self.invoices[f.source_id] = invoice_id
      self.provider[f.source_id] = detail(f)
    return await self.consent() if consent else None

  async def source_record(self, source_id: str, invoice_id: UUID, **values: Any) -> None:
    row = {"company_id": self.s.company_id, "user_id": self.s.user_id, "provider": "visma", "account_key": ACCOUNT_KEY, "resource": "salesInvoices", **values}
    await insert_row(self.session, "migration_source_records", source_id=source_id, target_id=invoice_id, **row)

  async def consent(self, **values: Any) -> str:
    return await insert_consent(self.session, self.s.company_id, provider="visma", **values)

  async def voucher(self, invoice_id: UUID) -> UUID:
    return await insert_posted_journal_entry(
      self.session,
      self.s,
      voucher_number=1,
      voucher_series="C",
      entry_date=date(2026, 10, 14),
      description="Omföring av RUT-avdrag",
      source_type="rot_rut_reclassification",
      source_id=invoice_id,
      lines=(Line("1513", debit_amount=3750), Line("1510", credit_amount=3750)),
    )

  async def run(self, mode: Any, *, budget_ms: int = 60_000) -> Any:
    ctx = DeductionBackfillContext(self.session, self.s.company_id, self.s.user_id, structlog.get_logger("test"))
    with capture_logs() as self.logs:
      return await run_deduction_backfill(ctx, mode=mode, budget_ms=budget_ms)

  async def report(self, mode: Any, **options: Any) -> dict[str, Any]:
    result = await self.run(mode, **options)
    assert isinstance(result, dict), result
    return result

  def ref(self, f: Fixture) -> dict[str, Any]:
    return {"invoiceId": str(self.invoices[f.source_id]), "invoiceNumber": f.number}

  async def state(self) -> list[Any]:
    """Everything a run may write."""
    queries = (
      "SELECT id, status, paid_amount, remaining_amount, deduction_total FROM invoices WHERE company_id = :c ORDER BY id",
      "SELECT id, status FROM journal_entries WHERE company_id = :c ORDER BY id",
      "SELECT account_number, is_active FROM chart_of_accounts WHERE company_id = :c ORDER BY account_number",
    )
    return [(await self.session.execute(text(sql), {"c": self.s.company_id})).all() for sql in queries]


@pytest_asyncio.fixture
async def backfill(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Backfill:
  monkeypatch.setattr(deduction_backfill, "_now", lambda: datetime(2026, 10, 14, 10, tzinfo=UTC))
  return Backfill(session, await seed_company(session), Fakes(monkeypatch))


class TestRefusedUpFront:
  async def test_not_applicable_without_visma_source_records(self, backfill: Backfill) -> None:
    await backfill.consent()
    await backfill.source_record("f-1", uuid4(), provider="fortnox")
    await backfill.source_record("v-1", uuid4(), resource="customers")
    assert await backfill.run("preview") == "NOT_APPLICABLE"
    assert backfill.resolve.calls == []

  @pytest.mark.parametrize("state", ["queued", "running", "retry_wait"])
  async def test_import_running_while_a_migration_job_is_active(self, backfill: Backfill, state: str) -> None:
    await backfill.seed(A)
    job = {"company_id": backfill.s.company_id, "user_id": backfill.s.user_id, "provider": "visma", "account_key": ACCOUNT_KEY}
    await insert_row(backfill.session, "migration_jobs", **job, resources=["salesInvoices"], state="completed", phase="completed")
    assert await backfill.run("preview") != "IMPORT_RUNNING"
    backfill.resolve.calls.clear()
    lease = {"worker_id": uuid4(), "lease_until": datetime(2027, 1, 1, tzinfo=UTC)} if state == "running" else {}
    await insert_row(backfill.session, "migration_jobs", **job, resources=["salesInvoices"], state=state, **lease)
    assert await backfill.run("apply") == "IMPORT_RUNNING"
    assert backfill.resolve.calls == []

  async def test_reconnect_required_without_a_live_visma_consent(self, backfill: Backfill) -> None:
    await backfill.seed(A, consent=False)
    await backfill.consent(status=3)
    await insert_consent(backfill.session, backfill.s.company_id, provider="fortnox")
    assert await backfill.run("preview") == "RECONNECT_REQUIRED"
    assert (backfill.resolve.calls, backfill.fetch.calls) == ([], [])

  async def test_reconnect_required_when_the_only_consent_has_expired(self, backfill: Backfill) -> None:
    consent = await backfill.seed(A)
    backfill.resolve.answer = ProviderCallError("PROVIDER_AUTH_EXPIRED", "visma", "token expired")
    assert await backfill.run("preview") == "RECONNECT_REQUIRED"
    assert backfill.resolve.args == [(str(backfill.s.company_id), consent)]
    [warning] = [entry for entry in backfill.logs if entry["log_level"] == "warning"]
    assert (warning["consentId"], warning["code"]) == (consent, "PROVIDER_AUTH_EXPIRED")
    assert backfill.fetch.calls == []

  async def test_different_company_when_the_consent_reaches_another_visma_company(self, backfill: Backfill) -> None:
    await backfill.seed(A)
    backfill.resolve.answer = OTHER_CONNECTION
    assert await backfill.run("preview") == "DIFFERENT_COMPANY"
    assert backfill.fetch.calls == []

  async def test_uses_the_consent_that_reaches_the_migrated_company_when_several_exist(self, backfill: Backfill) -> None:
    right = await backfill.seed(A, B, C, D)
    await backfill.consent(created_at=datetime(2027, 1, 1, tzinfo=UTC))
    backfill.resolve.answer = lambda _company, consent: CONNECTION if consent == right else OTHER_CONNECTION
    _accounts, apply, _repair = backfill.fake_writes()

    report = await backfill.report("apply")

    assert len(backfill.resolve.calls) == 2
    assert report["applied"]["invoices"] == 2
    trail = apply.calls[0][1]["trail"]
    assert (trail.provider, trail.consent_id) == ("visma", right)


class TestPreview:
  async def test_fills_the_buckets_and_writes_nothing(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C, D)
    writes = backfill.fake_writes()
    before = await backfill.state()

    report = await backfill.report("preview")

    assert {key: report[key] for key in ("mode", "complete", "stopReason", "candidates", "processed")} == {
      "mode": "preview",
      "complete": True,
      "stopReason": None,
      "candidates": 4,
      "processed": 4,
    }
    assert report["buckets"] == {
      "apply_unpaid": {"count": 1, "amount": 3750},
      "apply_partially_paid": {"count": 1, "amount": 3750},
      "apply_paid": {"count": 0, "amount": 0},
      "status_only": {"count": 1, "amount": 0},
      "review": {"count": 0, "amount": 0},
      "double_request": {"count": 0, "amount": 0},
    }
    assert (report["skipped"], report["failures"]) == ({"no_deduction": 1}, [])
    assert report["applied"] == {"invoices": 0, "amount": 0, "statusRepaired": 0}
    # In the invoices' own order, not the database's.
    assert [args[3]["id"] for args in backfill.fetch.args] == ["visma-A", "visma-B", "visma-C", "visma-D"]
    source = {"id": "visma-A", "detailId": "visma-A", "invoiceNumber": "1001", "issueDate": "2026-08-28", "creditNote": False}
    assert backfill.fetch.args[0] == ("visma", "token", "visma-company", source)
    assert [write.calls for write in writes] == [[], [], []]
    assert await backfill.state() == before

  async def test_re_reads_invoices_applied_earlier_and_flags_one_the_provider_has_since_requested(self, backfill: Backfill) -> None:
    await backfill.seed(A, E)
    await backfill.voucher(backfill.invoices["visma-E"])
    before = await backfill.state()

    report = await backfill.report("preview")

    assert report["candidates"] == 2
    assert report["buckets"]["double_request"] == {"count": 1, "amount": 3750}
    assert report["doubleRequests"] == [{**backfill.ref(E), "deductionTotal": 3750}]
    assert await backfill.state() == before

  async def test_leaves_out_invoices_of_another_visma_company_and_of_other_document_types(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C)
    ids = backfill.invoices
    await backfill.session.execute(text("UPDATE migration_source_records SET account_key = 'other' WHERE target_id = :i"), {"i": ids["visma-B"]})
    await backfill.session.execute(text("UPDATE invoices SET document_type = 'proforma' WHERE id = :i"), {"i": ids["visma-C"]})
    assert (await backfill.report("preview"))["candidates"] == 1


class TestApply:
  async def test_ensures_the_accounts_once_applies_each_apply_plan_and_repairs_each_status_only_plan(self, backfill: Backfill) -> None:
    consent = await backfill.seed(A, B, C, D)
    accounts, apply, repair = backfill.fake_writes()

    report = await backfill.report("apply")

    assert (report["mode"], report["complete"], report["stopReason"], report["candidates"], report["processed"]) == ("apply", True, None, 4, 4)
    assert report["applied"] == {"invoices": 2, "amount": 7500, "statusRepaired": 1}
    assert report["failures"] == []

    [((operation,), _)] = accounts.calls
    assert (operation.company_id, operation.user_id) == (backfill.s.company_id, backfill.s.user_id)
    writes = [name for name in backfill.fakes.order if name not in ("resolve_consent", "fetch_invoice_completion_detail")]
    assert writes == ["ensure_deduction_accounts", "apply_migrated_deduction", "repair_migrated_invoice_status", "apply_migrated_deduction"]

    applied = [(args[2].invoice_id, args[2].resulting_status, options["invoice_number"]) for args, options in apply.calls]
    assert applied == [(str(backfill.invoices["visma-A"]), "sent", "1001"), (str(backfill.invoices["visma-D"]), "partially_paid", "1004")]
    (company_id, user_id, _plan), options = apply.calls[0]
    assert (company_id, user_id, options["booking_date"]) == (backfill.s.company_id, backfill.s.user_id, TODAY)
    trail = options["trail"]
    assert (trail.provider, trail.consent_id, str(UUID(trail.correlation_id))) == ("visma", consent, trail.correlation_id)

    [((company_id, plan, repair_trail), _)] = repair.calls
    assert (company_id, plan.invoice_id, repair_trail) == (backfill.s.company_id, str(backfill.invoices["visma-B"]), trail)

  async def test_leaves_invoices_already_applied_alone_without_fetching_them(self, backfill: Backfill) -> None:
    applied_open = Fixture("visma-F", "1006", deduction_total=3750, deduction=RUT_OPEN)
    await backfill.seed(A, E, applied_open)
    await backfill.voucher(backfill.invoices["visma-E"])
    backfill.fake_writes()

    report = await backfill.report("apply")

    assert [args[3]["id"] for args in backfill.fetch.args] == ["visma-A"]
    assert report["skipped"] == {"already_applied": 1}
    # The paid one (E) is not even a candidate: apply mode never re-reads closed invoices.
    assert (report["candidates"], report["processed"]) == (2, 2)

  @pytest.mark.parametrize(
    ("error", "reason"),
    [
      (VismaApiError("Too many requests", 429), "rate_limited"),
      (ProviderCallError("PROVIDER_RATE_LIMITED", "visma", "slow down"), "rate_limited"),
      (VismaApiError("Unauthorized", 401), "reconnect"),
      (VismaApiError("Forbidden", 403), "reconnect"),
      (ProviderCallError("PROVIDER_AUTH_EXPIRED", "visma", "expired"), "reconnect"),
      # Reconnecting can never clear these: the classifier says the subscription.
      (VismaApiError("Forbidden", 403, "ForbiddenRequestException - No access to module: api_standard"), "subscription"),
      (ProviderCallError("PROVIDER_API_MODULE_INACTIVE", "visma", "module"), "subscription"),
    ],
    ids=["429", "rate limited call", "401", "403", "expired token", "inactive module", "classified module refusal"],
  )
  async def test_stops_on_the_detail_fetch_and_reports_progress(self, backfill: Backfill, error: Exception, reason: str) -> None:
    await backfill.seed(A, B, C, D)
    _accounts, apply, repair = backfill.fake_writes()
    backfill.provider["visma-B"] = error

    report = await backfill.report("apply")

    assert (report["complete"], report["stopReason"], report["candidates"], report["processed"]) == (False, reason, 4, 1)
    # A, before the stop, was written; nothing after it was.
    assert (len(apply.calls), repair.calls) == (1, [])
    assert report["applied"] == {"invoices": 1, "amount": 3750, "statusRepaired": 0}

  @pytest.mark.parametrize(
    "error",
    [
      ValueError(f"No open fiscal period found for booking date {TODAY}"),
      RuntimeError("Bookkeeping is locked through 2026-12-31"),
      TargetPeriodLockedError(TODAY, "2026"),
    ],
    ids=["no open year", "lock date", "locked year"],
  )
  async def test_stops_with_period_locked_when_the_voucher_cannot_be_booked_today(self, backfill: Backfill, error: Exception) -> None:
    await backfill.seed(A, B, C, D)
    _accounts, apply, repair = backfill.fake_writes()
    apply.answer = lambda *_args, **_options: DeductionFailed("book", error, None)

    report = await backfill.report("apply")

    assert (report["complete"], report["stopReason"], report["processed"]) == (False, "period_locked", 0)
    assert report["failures"] == [{**backfill.ref(A), "code": "PERIOD_LOCKED"}]
    assert (len(apply.calls), repair.calls) == (1, [])

  async def test_stops_with_accounts_when_the_accounts_cannot_be_activated(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C, D)
    accounts, apply, _repair = backfill.fake_writes()
    accounts.answer = False

    report = await backfill.report("apply")

    assert (report["complete"], report["stopReason"], report["processed"]) == (False, "accounts", 0)
    assert report["failures"] == [{**backfill.ref(A), "code": "ACCOUNTS_UNAVAILABLE"}]
    assert apply.calls == []

  async def test_records_a_refusal_and_an_apply_stage_error_per_invoice_and_goes_on(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C, D)
    _accounts, apply, _repair = backfill.fake_writes()
    apply.once = [DeductionRefused("DRIFT", None), DeductionFailed("apply", RuntimeError("deadlock"), "je-D")]

    report = await backfill.report("apply")

    assert (report["complete"], report["stopReason"], report["processed"]) == (True, None, 4)
    assert report["failures"] == [{**backfill.ref(A), "code": "DRIFT"}, {**backfill.ref(D), "code": "WRITE_FAILED_APPLY"}]
    assert report["applied"] == {"invoices": 0, "amount": 0, "statusRepaired": 1}
    [error] = [entry for entry in backfill.logs if entry["log_level"] == "error"]
    assert (error["stage"], error["journalEntryId"]) == ("apply", "je-D")

  async def test_stops_at_the_budget(self, backfill: Backfill) -> None:
    await backfill.seed(A)
    report = await backfill.report("apply", budget_ms=0)
    assert (report["complete"], report["stopReason"], report["processed"], backfill.fetch.calls) == (False, "deadline", 0, [])


class TestProviderAnswersPerInvoice:
  async def test_a_404_becomes_a_review_row_and_the_run_goes_on(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C, D)
    backfill.provider["visma-A"] = VismaApiError("Not found", 404)

    report = await backfill.report("preview")

    assert (report["complete"], report["stopReason"], report["candidates"], report["processed"]) == (True, None, 4, 4)
    assert report["review"] == [{**backfill.ref(A), "reason": "not_found_at_provider"}]
    assert report["buckets"]["review"] == {"count": 1, "amount": 0}
    assert report["buckets"]["apply_partially_paid"]["count"] == 1

  async def test_a_detail_the_provider_no_longer_has_is_a_review_row_too(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C, D)
    backfill.provider["visma-C"] = None

    report = await backfill.report("preview")

    assert report["review"] == [{**backfill.ref(C), "reason": "not_found_at_provider"}]
    assert report["skipped"] == {}

  async def test_any_other_fetch_failure_is_recorded_and_the_run_goes_on(self, backfill: Backfill) -> None:
    await backfill.seed(A, B, C, D)
    _accounts, apply, _repair = backfill.fake_writes()
    backfill.provider["visma-A"] = VismaApiError("Bad gateway", 502)

    report = await backfill.report("apply")

    assert (report["complete"], report["processed"]) == (True, 4)
    assert report["failures"] == [{**backfill.ref(A), "code": "FETCH_FAILED"}]
    assert [args[2].invoice_id for args in apply.args] == [str(backfill.invoices["visma-D"])]

  async def test_a_plan_a_person_must_look_at_carries_what_is_known(self, backfill: Backfill) -> None:
    await backfill.seed(A)
    buyers = [{"personnummer": BUYER, "amount": Decimal(1875)}] * 2
    backfill.provider["visma-A"] = detail(Fixture("visma-A", "1001", deduction={**RUT_OPEN, "buyers": buyers}))

    report = await backfill.report("preview")

    assert report["review"] == [{**backfill.ref(A), "reason": "several_buyers", "deductionTotal": 3750}]
    assert report["buckets"]["review"] == {"count": 1, "amount": 3750}


class TestWithTheRealWrites:
  async def _run(self, backfill: Backfill) -> dict[str, Any]:
    async with as_user(backfill.session, backfill.s.user_id, backfill.s.company_id):
      return await backfill.report("apply")

  async def test_books_the_deductions_and_a_second_run_finds_them_done(self, backfill: Backfill, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-personnummer-key")
    monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-personnummer-key")
    await backfill.seed(A, B, C, D)
    await insert_accounts(backfill.session, backfill.s.company_id, backfill.s.user_id, "1510", "1513")

    report = await self._run(backfill)

    assert (report["failures"], report["applied"]) == ([], {"invoices": 2, "amount": 7500, "statusRepaired": 1})
    rows = await backfill.session.execute(
      text("SELECT invoice_number, status, deduction_total, remaining_amount FROM invoices WHERE company_id = :c ORDER BY invoice_number"),
      {"c": backfill.s.company_id},
    )
    assert [tuple(row) for row in rows] == [
      ("1001", "sent", 3750, 6250),
      ("1002", "partially_paid", 0, 9000),
      ("1003", "sent", 0, 10000),
      ("1004", "partially_paid", 3750, 5250),
    ]
    vouchers = (await backfill.state())[1]
    assert [voucher.status for voucher in vouchers] == ["posted", "posted"]

    again = await self._run(backfill)
    assert (again["applied"], again["skipped"]) == ({"invoices": 0, "amount": 0, "statusRepaired": 0}, {"already_applied": 2, "no_deduction": 2})
    assert (await backfill.state())[1] == vouchers

  async def test_a_closed_year_stops_the_run_at_the_first_voucher(self, backfill: Backfill, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-personnummer-key")
    await backfill.seed(A, D)
    await insert_accounts(backfill.session, backfill.s.company_id, backfill.s.user_id, "1510", "1513")
    await backfill.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": backfill.s.fiscal_period_id})

    report = await self._run(backfill)

    assert (report["stopReason"], report["failures"]) == ("period_locked", [{**backfill.ref(A), "code": "PERIOD_LOCKED"}])
    assert (await backfill.state())[1] == []


async def test_the_account_key_leaves_out_every_character_but_letters_and_digits() -> None:
  assert deduction_backfill._NOT_ALPHANUMERIC.sub("", "SE 556677-8899.å") == "SE5566778899"
