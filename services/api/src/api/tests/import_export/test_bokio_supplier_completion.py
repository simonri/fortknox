"""Ports of src/extensions/general/arcim-migration/__tests__/bokio-supplier-{completion,worker,queue}.test.ts.

The lease, the completion RPC, the voucher resolver and the registration linker are the real ones against Postgres; the
provider (consent, register, hydration) and the payment-state refresh are stand-ins, as in the TS. The DTOs are what
mapBokioToSupplierInvoice and enrichBokioSupplierInvoice make of the TS tests' payloads."""

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.accounts.ops import DbResult
from api.migration_providers import complete_bokio_supplier_invoices as completion
from api.migration_providers import provider_client, provider_data_fetcher, refresh_migrated_payment_state
from api.migration_providers.complete_bokio_supplier_invoices import (
  BokioCompletionQueueError,
  BokioSupplierSnapshot,
  complete_bokio_supplier_invoices,
  match_bokio_supplier_invoices,
  run_bokio_supplier_completion,
)
from api.migration_providers.provider_data_fetcher import HydratedInvoices
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.banking.match_fakes import insert_supplier, insert_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines, post, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs


def amount(value: float) -> dict[str, Any]:
  return {"value": value, "currencyCode": "SEK"}


def source(source_id: str = "source", supplier: str = "supplier-source", name: str = "Supplier", **overrides: Any) -> dict[str, Any]:
  """A listed Bokio supplier invoice: 1 250 kr, nothing remaining."""
  return {
    "id": source_id,
    "invoiceNumber": "1001",
    "issueDate": "2026-01-02",
    "currencyCode": "SEK",
    "status": "paid",
    "lines": [],
    "legalMonetaryTotal": {"payableAmount": amount(1250)},
    "paymentStatus": {"paid": True, "balance": amount(0), "source": "balance"},
    "_raw": {"supplierRef": {"id": supplier, "name": name}},
    **overrides,
  }


def local(invoice_id: str = "local", supplier: str = "supplier", **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id,
    "supplier_id": supplier,
    "supplier_invoice_number": "1001",
    "invoice_date": "2026-01-02",
    "currency": "SEK",
    "total": 1250,
    "is_credit_note": False,
    **overrides,
  }


SUPPLIERS = [{"id": "supplier", "name": "Supplier"}]


def mapping(source_id: str = "source", target_id: str = "local", resource: str = "supplierInvoices") -> dict[str, str]:
  return {"resource": resource, "source_id": source_id, "target_id": target_id}


class TestHistoricalSupplierIdentity:
  def test_requires_supplier_number_date_currency_amount_and_credit_identity(self) -> None:
    assert len(match_bokio_supplier_invoices([local()], [source()], SUPPLIERS, [])) == 1
    for change in (
      {"total": 1250.01},
      {"currency": "EUR"},
      {"is_credit_note": True},
      {"invoice_date": "2026-01-03"},
      {"supplier_id": "other"},
      {"supplier_invoice_number": "1002"},
    ):
      assert match_bokio_supplier_invoices([local(**change)], [source()], SUPPLIERS, []) == {}, change

  def test_does_not_collapse_equal_invoice_numbers_from_different_suppliers(self) -> None:
    result = match_bokio_supplier_invoices(
      [local(), local("second", "supplier-2")],
      [source(), source("second-source", "party-2", "Second supplier")],
      [*SUPPLIERS, {"id": "supplier-2", "name": "Second supplier"}],
      [],
    )
    assert {row: dto["id"] for row, dto in result.items()} == {"local": "source", "second": "second-source"}

  def test_checks_ambiguity_across_the_full_population_and_refuses_conflicting_durable_identities(self) -> None:
    assert match_bokio_supplier_invoices([local(), local("complete")], [source()], SUPPLIERS, []) == {}
    assert match_bokio_supplier_invoices([local()], [source(), source("another")], SUPPLIERS, []) == {}
    assert match_bokio_supplier_invoices([local()], [source()], SUPPLIERS, [mapping(), mapping("another")]) == {}

  def test_refuses_a_source_already_mapped_to_another_invoice(self) -> None:
    assert match_bokio_supplier_invoices([local()], [source()], SUPPLIERS, [mapping(target_id="other")]) == {}

  def test_prefers_source_ids_over_names_but_still_verifies_immutable_facts(self) -> None:
    mappings = [mapping("supplier-source", "supplier", "suppliers"), mapping()]
    assert len(match_bokio_supplier_invoices([local()], [source(name="Renamed")], SUPPLIERS, mappings)) == 1
    assert match_bokio_supplier_invoices([local(total=1251)], [source()], SUPPLIERS, mappings) == {}

  def test_uses_a_durable_identity_for_number_less_invoices_and_still_checks_the_amount(self) -> None:
    dto = source(invoiceNumber="")
    assert len(match_bokio_supplier_invoices([local(supplier_invoice_number="")], [dto], SUPPLIERS, [mapping()])) == 1
    assert match_bokio_supplier_invoices([local(supplier_invoice_number="", total=1251)], [dto], SUPPLIERS, [mapping()]) == {}
    assert match_bokio_supplier_invoices([local(supplier_invoice_number="")], [dto], SUPPLIERS, []) == {}

  def test_recognises_an_invoice_stored_under_the_reused_number_rule_through_its_source_map_only(self) -> None:
    """crm#1039: a number the source reused is stored without a number and kept as payment_reference."""

    def moved(reference: str | None = "1001", **overrides: Any) -> dict[str, Any]:
      return local(supplier_invoice_number=None, payment_reference=reference, **overrides)

    assert match_bokio_supplier_invoices([moved()], [source()], SUPPLIERS, [mapping()])["local"]["id"] == "source"
    # The number alone never joins it, another reference is another invoice, and the other facts are still checked.
    assert match_bokio_supplier_invoices([moved()], [source()], SUPPLIERS, []) == {}
    # A stored number of its own is never overruled by the reference.
    other_number = local(supplier_invoice_number="2002", payment_reference="1001")
    for row in (moved("9999"), moved(None), moved(invoice_date="2026-01-03"), other_number):
      assert match_bokio_supplier_invoices([row], [source()], SUPPLIERS, [mapping()]) == {}

  def test_refuses_a_same_name_fallback_when_either_supplier_population_is_ambiguous(self) -> None:
    assert match_bokio_supplier_invoices([local()], [source()], [*SUPPLIERS, {"id": "other", "name": "Supplier"}], []) == {}
    assert match_bokio_supplier_invoices([local()], [source(), source("other-invoice", "other-party")], SUPPLIERS, []) == {}


# ── Orchestration ─────────────────────────────────────────────────────────────────────────────────────────────────


def listed(**overrides: Any) -> dict[str, Any]:
  """An open 1 250 kr invoice whose one row states no VAT rate."""
  raw = {"supplierRef": {"id": "source-party", "name": "Supplier"}, "journalEntryRef": {"id": "source-entry"}}
  line = {"id": "1", "quantity": 1, "unitPrice": amount(1000), "lineExtensionAmount": amount(1000)}
  payment = {"paid": False, "balance": amount(1250), "source": "balance"}
  return source(status="booked", lines=[line], paymentStatus=payment, _raw=raw, **overrides)


def hydrated(dto: dict[str, Any]) -> dict[str, Any]:
  """`listed` with its registration verifikat V7, whose moms corroborates the split."""
  return {
    **dto,
    "lines": [{**dto["lines"][0], "taxPercent": 25, "taxAmount": amount(250)}],
    "taxTotal": {"taxAmount": amount(250)},
    "legalMonetaryTotal": {"payableAmount": amount(1250), "lineExtensionAmount": amount(1000)},
    "sourceVoucher": {"series": "V", "number": 7, "date": "2026-01-02"},
    "supplierEvidence": {
      "version": 1,
      "sourceEntryId": "source-entry",
      "entryDate": "2026-01-02",
      "voucherKind": "registration",
      "vatSource": "voucher",
      "vatReason": "corroborated",
      "bookedVat": 250,
      "itemsComplete": True,
    },
  }


class Bokio:
  """An enrolled-able company with one migrated Bokio invoice and the verifikat that booked it."""

  def __init__(self, session: AsyncSession, seeded: Seeded, consent: UUID, invoice: UUID, entry: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.consent, self.invoice, self.entry = session, seeded.company_id, consent, invoice, entry
    self.monkeypatch = monkeypatch
    self.listed = [listed()]
    self.unhydrated: frozenset[str] = frozenset()
    self.provider_calls: list[str] = []
    self.refreshes: list[dict[str, Any]] = []
    self.rpc_calls: list[tuple[Any, ...]] = []
    self._real_rpc = completion.complete_bokio_supplier_invoice
    self.lose_reply = False
    monkeypatch.setattr(provider_client, "resolve_consent", self._resolve_consent)
    monkeypatch.setattr(provider_data_fetcher, "fetch_supplier_invoices_direct", self._fetch)
    monkeypatch.setattr(provider_data_fetcher, "hydrate_supplier_invoices", self._hydrate)
    monkeypatch.setattr(refresh_migrated_payment_state, "refresh_migrated_supplier_payment_state", self._refresh)
    monkeypatch.setattr(completion, "complete_bokio_supplier_invoice", self._rpc)

  @property
  def connection(self) -> provider_client.ResolvedConsent:
    return {"consent": {"provider": "bokio", "org_number": "556000-0000"}, "accessToken": "token", "providerCompanyId": "provider-company"}

  @property
  def snapshot(self) -> BokioSupplierSnapshot:
    return BokioSupplierSnapshot(self.connection, self.listed)

  async def _resolve_consent(self, _session: AsyncSession, company_id: str, consent_id: str) -> provider_client.ResolvedConsent:
    assert (company_id, consent_id) == (str(self.company), str(self.consent))
    return self.connection

  async def _fetch(self, *_args: Any) -> list[dict[str, Any]]:
    self.provider_calls.append("list")
    return self.listed

  async def _hydrate(self, _provider: str, _token: str, _company: str, invoices: list[dict[str, Any]], _budget: float) -> HydratedInvoices:
    self.provider_calls.append("hydrate")
    return HydratedInvoices(invoices=[hydrated(dto) for dto in invoices], unhydrated_ids=self.unhydrated)

  async def _refresh(self, _session: AsyncSession, **options: Any) -> dict[str, Any]:
    self.refreshes.append(options)
    return {"updated": 0}

  async def _rpc(self, *args: Any) -> dict[str, Any]:
    self.rpc_calls.append(args)
    receipt = await self._real_rpc(*args)
    if self.lose_reply:
      self.lose_reply = False
      raise RuntimeError("lost response")
    return receipt

  @property
  def plan(self) -> dict[str, Any]:
    return cast(dict[str, Any], self.rpc_calls[0][7])

  async def complete(self, **options: Any) -> dict[str, Any]:
    given = {"snapshot": self.snapshot, **options}
    return await complete_bokio_supplier_invoices(self.session, company_id=str(self.company), consent_id=str(self.consent), **given)

  async def run(self) -> list[dict[str, Any]]:
    return await run_bokio_supplier_completion(self.session, completion._now_ms() + 60_000)

  async def enroll(self, **columns: Any) -> None:
    """A company enrolled and due, with no run holding it."""
    row = {"next_attempt_at": datetime.now(UTC) - timedelta(hours=1), "run_id": None, **columns}
    await self.session.execute(
      text("""INSERT INTO bokio_supplier_completion_work (company_id, user_id, consent_id, account_key, next_attempt_at, run_id)
              SELECT company_id, user_id, :consent, '5560000000', :next_attempt_at, :run_id FROM company_members WHERE company_id = :c"""),
      {"c": self.company, "consent": self.consent, **row},
    )

  async def tried(self, outcome: str, *, created: timedelta, next_attempt: datetime) -> None:
    await self.enroll()
    await self.session.execute(
      text("""INSERT INTO bokio_supplier_completion_entries (company_id, invoice_id, outcome, run_id, receipt, created_at, next_attempt_at)
              VALUES (:c, :i, :outcome, gen_random_uuid(), '{}', :created, :next)"""),
      {"c": self.company, "i": self.invoice, "outcome": outcome, "created": datetime.now(UTC) - created, "next": next_attempt},
    )

  async def value(self, sql: str) -> Any:
    return (await self.session.execute(text(sql), {"c": self.company})).scalar_one_or_none()

  async def next_attempt(self) -> Any:
    """'infinity', or seconds from now."""
    return await self.value("""SELECT CASE WHEN isfinite(next_attempt_at) THEN to_jsonb(extract(epoch FROM next_attempt_at - clock_timestamp()))
                                           ELSE to_jsonb(next_attempt_at::text) END FROM bokio_supplier_completion_work WHERE company_id = :c""")

  async def held_by(self) -> UUID | None:
    return cast(UUID | None, await self.value("SELECT run_id FROM bokio_supplier_completion_work WHERE company_id = :c"))

  async def stored(self) -> tuple[Any, ...]:
    row = await self.session.execute(
      text("SELECT subtotal, vat_amount, registration_journal_entry_id FROM supplier_invoices WHERE id = :id"), {"id": self.invoice}
    )
    return tuple(row.one())


@pytest_asyncio.fixture
async def bokio(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Bokio:
  seeded = await seed_company(session)
  consent = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, provider, org_number, status) VALUES (:id, :c, 'Bokio', 'bokio', '556000-0000', 1)"),
    {"id": consent, "c": seeded.company_id},
  )
  await session.execute(
    text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'bokio', 'not-a-real-token')"), {"id": consent}
  )
  supplier = await insert_supplier(session, seeded.company_id, seeded.user_id, name="Supplier")
  invoice = await insert_supplier_invoice(
    session,
    seeded.company_id,
    seeded.user_id,
    supplier_id=supplier,
    supplier_invoice_number="1001",
    invoice_date=date(2026, 1, 2),
    due_date=date(2026, 2, 2),
    total=1250,
    total_sek=1250,
    subtotal=1250,
    subtotal_sek=1250,
    vat_amount=0,
    vat_amount_sek=0,
  )
  entry = await insert_draft_journal_entry(session, seeded, voucher_number=1, entry_date=date(2026, 1, 2), source_type="import")
  await session.execute(text("UPDATE journal_entries SET source_voucher_series = 'V', source_voucher_number = 7 WHERE id = :id"), {"id": entry})
  await insert_lines(session, entry, (Line("4000", debit_amount=1000), Line("2641", debit_amount=250), Line("2440", credit_amount=1250)))
  await post(session, entry)
  return Bokio(session, seeded, consent, invoice, entry, monkeypatch)


def partial(result: dict[str, Any], **expected: Any) -> bool:
  return expected.items() <= result.items()


@pytest.mark.asyncio
class TestCompletionOrchestration:
  async def test_previews_with_one_shared_provider_snapshot_and_no_enrollment(self, bokio: Bokio) -> None:
    snapshot = bokio.snapshot
    result = await bokio.complete(snapshot=snapshot)
    assert partial(result, dryRun=True, attempted=1, changed=1, rows=0, pending=0, partial=False)
    assert bokio.provider_calls == ["hydrate"]
    [refresh] = bokio.refreshes
    assert refresh["snapshot"] is snapshot
    assert (set(refresh["eligible_invoice_ids"]), refresh["dry_run"]) == ({str(bokio.invoice)}, True)
    assert len(bokio.rpc_calls) == 1
    assert bokio.rpc_calls[0][8] is True
    assert bokio.plan["voucher_id"] == str(bokio.entry)
    assert bokio.plan["header"] == {"subtotal": 1000, "vat_amount": 250}
    # Bokio's rows carry no account, so none is stored.
    assert "items" not in bokio.plan
    # Nothing was written, enrolled or linked.
    assert await bokio.stored() == (1250, 0, None)
    assert await bokio.value("SELECT count(*) FROM bokio_supplier_completion_work WHERE company_id = :c") == 0

  async def test_writes_the_split_links_the_registration_verifikat_and_releases_the_lease(self, bokio: Bokio) -> None:
    result = await bokio.complete(dry_run=False, start=True, snapshot=None)
    assert partial(result, dryRun=False, attempted=1, changed=1, failed=0, pending=0, paymentRefresh={"updated": 0}, nextAttemptAt=None)
    assert result["reports"] == [{"invoiceId": str(bokio.invoice), "outcome": "completed", "changed": True}]
    assert bokio.provider_calls == ["list", "hydrate"]
    assert await bokio.stored() == (1000, 250, bokio.entry)
    assert await bokio.held_by() is None

  async def test_reads_the_state_the_payment_refresh_left_before_completing(self, bokio: Bokio) -> None:
    async def refresh(session: AsyncSession, **_options: Any) -> dict[str, Any]:
      await session.execute(text("ALTER TABLE supplier_invoices DISABLE TRIGGER USER"))
      await session.execute(text("UPDATE supplier_invoices SET updated_at = updated_at + interval '1 hour' WHERE id = :id"), {"id": bokio.invoice})
      await session.execute(text("ALTER TABLE supplier_invoices ENABLE TRIGGER USER"))
      return {"updated": 1}

    bokio.monkeypatch.setattr(refresh_migrated_payment_state, "refresh_migrated_supplier_payment_state", refresh)
    result = await bokio.complete(dry_run=False, start=True)
    assert result["reports"][0]["outcome"] == "completed"

  async def test_does_no_work_when_another_run_owns_the_lease(self, bokio: Bokio) -> None:
    other = uuid4()
    await bokio.enroll(run_id=other)
    await bokio.session.execute(text("UPDATE bokio_supplier_completion_work SET lease_until = clock_timestamp() + interval '4 minutes'"))
    assert partial(await bokio.complete(dry_run=False), busy=True, attempted=0)
    assert (bokio.provider_calls, bokio.refreshes, bokio.rpc_calls) == ([], [], [])
    assert await bokio.held_by() == other

  async def test_reads_the_atomic_receipt_after_an_uncertain_write_and_releases_the_lease(self, bokio: Bokio) -> None:
    bokio.lose_reply = True
    result = await bokio.complete(dry_run=False, start=True)
    assert partial(result, changed=1, attempted=1, failed=1, pending=0)
    assert result["reports"] == [{"invoiceId": str(bokio.invoice), "outcome": "completed", "changed": True}]
    assert bokio.rpc_calls[1][7] == {"reason": "write_rejected"}
    # Completed, not linked: the uncertain reply does not say what landed.
    assert await bokio.stored() == (1000, 250, None)
    assert await bokio.held_by() is None

  async def test_does_not_derive_a_split_from_a_voucher_claimed_by_another_source_invoice_outside_the_batch(self, bokio: Bokio) -> None:
    bokio.listed.append(listed() | {"id": "other-source", "invoiceNumber": "other-number"})
    await bokio.complete(dry_run=False, start=True)
    assert not {"voucher_id", "header"} & bokio.plan.keys()
    assert await bokio.stored() == (1250, 0, None)

  async def test_defers_an_invoice_whose_detail_was_not_read(self, bokio: Bokio) -> None:
    bokio.unhydrated = frozenset({"source"})
    await bokio.complete()
    assert (bokio.plan["reason"], bokio.plan["clear_fabricated_date"]) == ("provider_evidence_deferred", False)

  async def test_checkpoints_an_invoice_with_no_source_match(self, bokio: Bokio) -> None:
    bokio.listed = [listed(invoiceNumber="2002")]
    result = await bokio.complete(dry_run=False, start=True)
    assert partial(result, attempted=1, changed=0, unresolved=1)
    assert bokio.rpc_calls[0][5] is None
    assert bokio.plan == {"reason": "unmatched_or_ambiguous"}

  async def test_defers_an_exhausted_deadline_before_any_query_or_provider_request(self, bokio: Bokio) -> None:
    result = await bokio.complete(snapshot=None, deadline=completion._now_ms() - 1)
    assert partial(result, partial=True, attempted=0)
    assert (bokio.provider_calls, bokio.rpc_calls) == ([], [])

  async def test_a_deadline_that_cuts_off_a_query_leaves_a_usable_session(self, bokio: Bokio) -> None:
    async def hangs(session: AsyncSession, *_args: Any) -> list[Any]:
      await session.execute(text("SELECT pg_sleep(30)"))
      return []

    bokio.monkeypatch.setattr(completion.voucher_ref_resolver, "fetch_vouchers_for_numbers", hangs)
    result = await bokio.complete(deadline=completion._now_ms() + 1000)
    assert partial(result, partial=True, attempted=0, pending=1)
    assert await bokio.session.scalar(text("SELECT 1")) == 1

  async def test_retries_an_invoice_complete_but_for_its_vat_split(self, bokio: Bokio) -> None:
    """Its rows, document, verifikat and payment date are in place; a finished one is no candidate."""
    row = {"has_items": True, "document_id": uuid4(), "registration_journal_entry_id": uuid4(), "invoice_date": "2026-01-02"}
    row |= {"paid_at": datetime(2026, 1, 5, tzinfo=UTC), "total": 1250}
    assert completion._is_unfinished({**row, "subtotal": 1250, "vat_amount": 0})
    assert not completion._is_unfinished({**row, "subtotal": 1000, "vat_amount": 250})
    assert completion._is_unfinished({**row, "subtotal": 1000, "vat_amount": 250, "paid_at": datetime(2026, 1, 2, tzinfo=UTC)})

  async def test_refuses_a_consent_of_another_provider(self, bokio: Bokio) -> None:
    async def visma(*_args: Any) -> dict[str, Any]:
      return {**bokio.connection, "consent": {"provider": "visma"}}

    bokio.monkeypatch.setattr(provider_client, "resolve_consent", visma)
    with pytest.raises(RuntimeError, match="BOKIO_CONSENT_REQUIRED"):
      await bokio.complete(snapshot=None)


@pytest.mark.asyncio
class TestEndConditionOfTheUnattendedPass:
  async def test_retires_an_invoice_tried_for_a_week_and_says_the_company_has_no_work_left(self, bokio: Bokio) -> None:
    await bokio.tried("unmatched_or_ambiguous", created=timedelta(days=30), next_attempt=datetime.now(UTC) - timedelta(days=1))
    result = await bokio.complete(dry_run=False, retire_after_days=7)
    assert partial(result, attempted=0, retired=1, pending=0, nextAttemptAt="infinity")
    assert bokio.rpc_calls == []

  async def test_keeps_a_short_deferral_open_and_names_when_it_is_due(self, bokio: Bokio) -> None:
    due = (datetime.now(UTC) + timedelta(minutes=10)).replace(microsecond=123_000)
    await bokio.tried("provider_evidence_deferred", created=timedelta(days=30), next_attempt=due)
    result = await bokio.complete(dry_run=False, retire_after_days=7)
    assert partial(result, attempted=0, retired=0, nextAttemptAt=due.strftime("%Y-%m-%dT%H:%M:%S.123Z"))

  async def test_still_tries_an_invoice_first_tried_within_the_week(self, bokio: Bokio) -> None:
    await bokio.tried("unmatched_or_ambiguous", created=timedelta(days=3), next_attempt=datetime.now(UTC) - timedelta(minutes=15))
    assert partial(await bokio.complete(dry_run=False, retire_after_days=7), attempted=1, retired=0, nextAttemptAt=None)

  async def test_retries_everything_when_a_person_asks(self, bokio: Bokio) -> None:
    await bokio.tried("unmatched_or_ambiguous", created=timedelta(days=30), next_attempt=datetime.now(UTC) - timedelta(days=1))
    assert partial(await bokio.complete(dry_run=False, start=True), attempted=1, retired=0, nextAttemptAt=None)

  async def test_parks_a_company_with_nothing_left_after_the_release(self, bokio: Bokio) -> None:
    await bokio.tried("unmatched_or_ambiguous", created=timedelta(days=30), next_attempt=datetime.now(UTC) - timedelta(days=1))
    [result] = await bokio.run()
    assert result["nextAttemptAt"] == "infinity"
    assert (await bokio.next_attempt(), await bokio.held_by()) == ("infinity", None)

  async def test_does_not_park_a_company_another_run_took_since(self, bokio: Bokio) -> None:
    await bokio.enroll()
    other = uuid4()

    async def complete(session: AsyncSession, **_options: Any) -> dict[str, Any]:
      await session.execute(text("UPDATE bokio_supplier_completion_work SET run_id = :run"), {"run": other})
      return {"nextAttemptAt": "infinity", "partial": False, "busy": False}

    bokio.monkeypatch.setattr(completion, "complete_bokio_supplier_invoices", complete)
    await bokio.run()
    assert await bokio.held_by() == other
    assert await bokio.next_attempt() != "infinity"


@pytest.mark.asyncio
class TestACompanyWhoseClaimFails:
  """A company whose claim itself failed was never released, so it kept its place at the head of the queue, on every run,
  with a warning that named no error."""

  async def test_waits_an_hour_behind_the_others_when_the_claim_could_not_be_made(self, bokio: Bokio) -> None:
    async def fails(*_args: Any) -> None:
      raise RpcRaise("connection failure", "08006")

    await bokio.enroll()
    bokio.monkeypatch.setattr(completion, "claim_bokio_supplier_completion", fails)
    with capture_logs() as logs:
      assert await bokio.run() == [{"failed": 1, "partial": True}]
    assert await bokio.next_attempt() == pytest.approx(3600, abs=30)
    assert logs == [
      {
        "log_level": "warning",
        "event": "enrolled company completion deferred",
        "companyId": str(bokio.company),
        "reason": "claim_bokio_supplier_completion: 08006",
      }
    ]

  async def test_leaves_a_company_whose_run_was_released_a_minute_ahead_alone(self, bokio: Bokio) -> None:
    async def fails(*_args: Any) -> None:
      raise RuntimeError("provider down")

    await bokio.enroll()
    bokio.monkeypatch.setattr(provider_client, "resolve_consent", fails)
    assert await bokio.run() == [{"failed": 1, "partial": True}]
    assert await bokio.held_by() is None
    assert 0 < await bokio.next_attempt() < 120

  async def test_is_parked_and_reported_once_as_an_error_when_the_claim_was_refused(self, bokio: Bokio) -> None:
    await bokio.enroll()
    await bokio.session.execute(text("UPDATE provider_consents SET status = 2 WHERE id = :id"), {"id": bokio.consent})
    with capture_logs() as logs:
      await bokio.run()
    assert await bokio.next_attempt() == "infinity"
    assert logs == [
      {
        "log_level": "error",
        "event": "Bokio supplier completion parked: its connection is gone or names another account",
        "companyId": str(bokio.company),
        "consentId": str(bokio.consent),
        "reason": "claim_bokio_supplier_completion: P0001",
      }
    ]

  async def test_raises_a_queue_read_failure_with_the_database_code_on_it(self, bokio: Bokio) -> None:
    async def denied(*_args: Any) -> DbResult:
      return DbResult(rows=[], error=RpcRaise("permission denied", "42501"))

    bokio.monkeypatch.setattr(completion, "attempt", denied)
    with pytest.raises(BokioCompletionQueueError, match="BOKIO_COMPLETION_QUEUE_READ_FAILED") as raised:
      await bokio.run()
    assert raised.value.code == "42501"
