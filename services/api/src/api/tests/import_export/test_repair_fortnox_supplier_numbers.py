"""Port of src/extensions/general/arcim-migration/lib/__tests__/repair-fortnox-supplier-numbers.test.ts (22 cases, crm#1157
step 3a): the collector behind repair_fortnox_supplier_invoice_numbers. It reads the supplier's number from the raw Fortnox
field, takes stored import payloads first, asks Fortnox only for invoices they do not cover, reports an expired connection
instead of failing, and never repairs a company whose records carry no InvoiceNumber.

Where the TS mocked the tables and the RPCs, the payloads, the invoices and the repair are real here; only Fortnox is
replaced. The repair's own rules are tested in tests/parties/test_fortnox_supplier_numbers_pg.py."""

import copy
from collections.abc import Sequence
from datetime import date
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.migration_providers import repair_fortnox_supplier_numbers as repair
from api.migration_providers.fortnox_mapper import map_fortnox_to_supplier_invoice
from api.migration_providers.migration_payload import seal_migration_payload
from api.migration_providers.provider_errors import ConsentResolutionError, ProviderCallError
from api.migration_providers.repair_fortnox_supplier_numbers import (
  FortnoxNumberRecord,
  FortnoxRecordCollection,
  apply_fortnox_number_repair,
  collect_fortnox_records,
  corrected_companies,
  fortnox_number_record,
  repair_blocker,
  repair_fortnox_supplier_numbers,
  revert_fortnox_number_repair,
)
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.fixtures.pg import Seeded, insert_company, scalar, seed_company
from api.tests.import_export.arcim import Fakes, insert_consent, insert_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = "company-1"
ACTOR: repair.RepairActor = {"type": "user", "id": str(uuid4()), "label": "test"}
_order = count(1)


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "fortnox-number-repair-test-only")


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  fakes = Fakes(monkeypatch)
  fakes.patch(repair, "resolve_consent", {"consent": {}, "accessToken": "tok"})
  fakes.patch(repair, "fetch_migration_page")
  return fakes


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


def raw(given: str, *number: Any, **extra: Any) -> dict[str, Any]:
  record = {"GivenNumber": given, "InvoiceDate": "2026-06-01", "DueDate": "2026-06-30", "SupplierName": "Frakt AB", "Total": 1250, "Currency": "SEK"}
  return {**record, **({"InvoiceNumber": number[0]} if number else {}), **extra}


def dto(record: dict[str, Any]) -> dict[str, Any]:
  return dict(map_fortnox_to_supplier_invoice(record))


def read(record: dict[str, Any], source: repair.RecordSource = "fortnox") -> FortnoxNumberRecord:
  found = fortnox_number_record(dto(record), COMPANY, source)
  assert found is not None
  return found


def fields(records: Sequence[FortnoxNumberRecord]) -> list[tuple[str, str | None, str]]:
  return [(record["given_number"], record["invoice_number"], record["source"]) for record in records]


async def store(session: AsyncSession, c: Seeded, *payloads: str) -> None:
  """A Fortnox import's stored payloads, as sealed."""
  job = await insert_row(
    session,
    "migration_jobs",
    company_id=c.company_id,
    user_id=c.user_id,
    provider="fortnox",
    account_key="5560000000",
    resources=["supplierInvoices"],
    phase="completed",
    state="completed",
  )
  for payload in payloads:
    n = next(_order)
    row = {"id": UUID(int=(4 << 76) | (8 << 60) | n), "source_id": str(n), "resource_order": 1, "payload": payload, "payload_hash": "h"}
    await insert_row(session, "migration_job_chunks", job_id=job, company_id=c.company_id, resource="supplierInvoices", **row)


def sealed(record: dict[str, Any]) -> str:
  return seal_migration_payload(dto(record))["payload"]


async def invoice(session: AsyncSession, c: Seeded, number: str, fortnox: str | None) -> UUID:
  """A 1 250 kr invoice of 2026-06-01, of a supplier of its own."""
  supplier = await insert_row(session, "suppliers", user_id=c.user_id, company_id=c.company_id, name=f"Leverantör {uuid4()}")
  amounts = dict.fromkeys(("subtotal", "total", "remaining_amount"), 1250)
  row = {"supplier_invoice_number": number, "fortnox_number": fortnox, "arrival_number": next(_order), "vat_amount": 0, **amounts}
  days = {"invoice_date": date(2026, 6, 1), "due_date": date(2026, 6, 30)}
  return await insert_row(session, "supplier_invoices", user_id=c.user_id, company_id=c.company_id, supplier_id=supplier, **row, **days)


async def number_of(session: AsyncSession, invoice_id: UUID) -> str | None:
  return await scalar(session, "SELECT supplier_invoice_number FROM supplier_invoices WHERE id = :id", id=invoice_id)


async def freeze(session: AsyncSession, c: Seeded) -> None:
  await session.execute(
    text("""INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
            VALUES (:c, :r, 'a reset made for this test', '{}', '{}')"""),
    {"c": c.company_id, "r": await insert_company(session, c.user_id)},
  )


class TestFortnoxNumberRecord:
  async def test_reads_the_lopnummer_and_the_supplier_number_from_the_raw_fields_with_the_header_the_import_stores(self) -> None:
    assert read(raw("367", "INV-9001")) == {
      "given_number": "367",
      "invoice_number": "INV-9001",
      "invoice_date": "2026-06-01",
      "total": 1250,
      "currency": "SEK",
      "is_credit_note": False,
      "source": "fortnox",
    }

  async def test_reads_the_header_of_a_stored_list_record_whose_total_fortnox_serialised_as_a_string(self) -> None:
    # A payload sealed before the string Total was parsed has no usable total in its amounts. Read from the DTO, every
    # ordinary invoice read as header_mismatch; read from _raw it has its total.
    sealed_before = copy.deepcopy(dto(raw("403", "6994", Total="1415.00", Balance="1415.00")))
    for amount in ("taxInclusiveAmount", "payableAmount"):
      sealed_before["legalMonetaryTotal"][amount]["value"] = "0.00"
    record = fortnox_number_record(sealed_before, COMPANY, "stored_payload")
    assert record is not None
    assert (record["given_number"], record["invoice_number"], record["invoice_date"]) == ("403", "6994", "2026-06-01")
    assert (record["total"], record["currency"], record["is_credit_note"]) == (1415, "SEK", False)

  async def test_keeps_a_numeric_supplier_number_as_text_and_a_credit_note_as_a_magnitude_beside_its_flag(self) -> None:
    record = read(raw("12", 21879926, Total=-400, Credit=True), "stored_payload")
    assert (record["given_number"], record["invoice_number"], record["total"], record["is_credit_note"]) == ("12", "21879926", 400, True)

  async def test_has_no_supplier_number_when_fortnox_sends_none_and_no_record_without_a_lopnummer(self) -> None:
    assert read(raw("13"))["invoice_number"] is None
    assert fortnox_number_record(dto(raw("", "INV-1")), COMPANY, "fortnox") is None

  async def test_trims_the_supplier_number_the_way_the_import_stores_it_and_reads_a_blank_one_as_none(self) -> None:
    assert read(raw("15", "  INV-15 "))["invoice_number"] == "INV-15"
    assert read(raw("16", "   "))["invoice_number"] is None

  async def test_never_takes_the_mappers_invoice_number_for_the_supplier_number(self) -> None:
    # A payload stored before step 2 carries the löpnummer in invoiceNumber.
    record = fortnox_number_record({**dto(raw("14")), "invoiceNumber": "14"}, COMPANY, "stored_payload")
    assert record is not None
    assert record["invoice_number"] is None


class TestCollect:
  async def test_uses_the_stored_payloads_alone_when_they_cover_every_invoice(self, session: AsyncSession, seeded: Seeded, fakes: Fakes) -> None:
    await store(session, seeded, sealed(raw("1", "A-1")), sealed(raw("2", "A-2")))
    for given in ("1", "2"):
      await invoice(session, seeded, f"A-{given}", given)
    found = await collect_fortnox_records(session, str(seeded.company_id), fetch_from_fortnox=True)
    assert (found.stored, found.fetched, found.uncovered, found.fortnox, found.invoice_number_seen) == (2, 0, 0, "not_needed", True)
    assert fields(found.records) == [("1", "A-1", "stored_payload"), ("2", "A-2", "stored_payload")]
    assert fakes.resolve_consent.calls == []

  async def test_asks_fortnox_for_what_no_payload_covers_every_page_and_lets_its_current_record_win(
    self, session: AsyncSession, seeded: Seeded, fakes: Fakes
  ) -> None:
    await store(session, seeded, sealed(raw("1", "OLD-1")))
    await invoice(session, seeded, "OLD-1", "1")
    await invoice(session, seeded, "7", "7")
    for number in ("2", "3", "4"):
      await invoice(session, seeded, number, None)
    await insert_consent(session, seeded.company_id)
    fakes.fetch_migration_page.once = [
      {"items": [dto(raw("1", "NEW-1")), dto(raw("5", "A-5"))], "nextPage": 2, "total": 3},
      {"items": [dto(raw("6", "A-6"))], "nextPage": None, "total": 3},
    ]
    found = await collect_fortnox_records(session, str(seeded.company_id), fetch_from_fortnox=True)
    assert fakes.fetch_migration_page.calls == [(("fortnox", "tok", None, "supplierInvoices", page), {"all_supplier_invoices": True}) for page in (1, 2)]
    # The three without a löpnummer, and number 7, which Fortnox does not list either.
    assert (found.stored, found.fetched, found.fortnox, found.uncovered) == (1, 3, "fetched", 4)
    assert fields(found.records) == [("1", "NEW-1", "fortnox"), ("5", "A-5", "fortnox"), ("6", "A-6", "fortnox")]

  async def test_reports_an_expired_connection_after_trying_every_consent_and_keeps_the_stored_records(
    self, session: AsyncSession, seeded: Seeded, fakes: Fakes
  ) -> None:
    await store(session, seeded, sealed(raw("1", "A-1")))
    await invoice(session, seeded, "2", None)
    for _ in range(2):
      await insert_consent(session, seeded.company_id)
    fakes.resolve_consent.once = [
      ProviderCallError("PROVIDER_AUTH_EXPIRED", "fortnox", "expired"),
      ConsentResolutionError(403, "Consent is not in a valid status"),
    ]
    found = await collect_fortnox_records(session, str(seeded.company_id), fetch_from_fortnox=True)
    assert len(fakes.resolve_consent.calls) == 2
    assert (found.fortnox, found.fortnox_error, found.stored, found.fetched) == ("consent_expired", "Consent is not in a valid status", 1, 0)
    assert len(found.records) == 1

  async def test_reports_a_missing_consent_a_skipped_fetch_and_any_other_failure_without_raising(
    self, session: AsyncSession, seeded: Seeded, fakes: Fakes
  ) -> None:
    company_id = str(seeded.company_id)
    await invoice(session, seeded, "2", None)
    assert (await collect_fortnox_records(session, company_id, fetch_from_fortnox=True)).fortnox == "no_consent"

    await insert_consent(session, seeded.company_id)
    assert (await collect_fortnox_records(session, company_id, fetch_from_fortnox=False)).fortnox == "skipped"
    assert fakes.resolve_consent.calls == []

    fakes.fetch_migration_page.answer = RuntimeError("socket hang up")
    found = await collect_fortnox_records(session, company_id, fetch_from_fortnox=True)
    assert (found.fortnox, found.fortnox_error) == ("failed", "socket hang up")

  async def test_counts_a_stored_payload_that_cannot_be_opened_instead_of_failing_the_company(self, session: AsyncSession, seeded: Seeded) -> None:
    await store(session, seeded, "AAAA")
    found = await collect_fortnox_records(session, str(seeded.company_id), fetch_from_fortnox=False)
    assert (found.unreadable, found.stored) == (1, 0)


def _record(given: str, number: str | None) -> FortnoxNumberRecord:
  header = {"invoice_date": "2026-06-01", "total": 1250, "currency": "SEK", "is_credit_note": False}
  return {"given_number": given, "invoice_number": number, "source": "stored_payload", **header}  # type: ignore[typeddict-item]


class TestRepairBlocker:
  @staticmethod
  def _collection(*numbers: str | None) -> FortnoxRecordCollection:
    records = [_record("1", number) for number in numbers]
    return FortnoxRecordCollection(COMPANY, records, stored=1, fetched=0, unreadable=0, uncovered=0, fortnox="not_needed")

  async def test_stops_a_company_whose_records_carry_no_invoice_number_at_all(self) -> None:
    assert repair_blocker(self._collection(None, " ")) == "field_missing"

  async def test_stops_a_company_with_no_records_and_lets_one_through_that_has_a_supplier_number(self) -> None:
    assert repair_blocker(self._collection()) == "no_records"
    assert repair_blocker(self._collection("A-1", None)) is None


class TestApply:
  async def test_sends_the_whole_company_at_once_so_the_reused_number_rule_sees_every_record(self, session: AsyncSession, seeded: Seeded) -> None:
    first = await invoice(session, seeded, "1", "1")
    for given in ("2", "3"):
      await invoice(session, seeded, given, given)
    # Numbers 1 and 3 are one supplier's, a month apart under the same printed number.
    await session.execute(
      text("""UPDATE supplier_invoices SET invoice_date = '2026-07-01', due_date = '2026-07-31',
                                       supplier_id = (SELECT supplier_id FROM supplier_invoices WHERE id = :id)
               WHERE company_id = :c AND fortnox_number = '3'"""),
      {"id": first, "c": seeded.company_id},
    )
    records = [_record("1", "A-1"), _record("2", "A-2"), {**_record("3", "A-1"), "invoice_date": "2026-07-01"}]
    result = await apply_fortnox_number_repair(session, str(seeded.company_id), records, dry_run=True)
    assert result.counts == {"corrected": 2, "reused_number": 1}
    assert [(row["given_number"], row["outcome"]) for row in result.rows] == [("1", "corrected"), ("2", "corrected"), ("3", "reused_number")]
    assert result.correlation_id is None
    assert await number_of(session, first) == "1"

  async def test_passes_the_actor_and_one_correlation_id_on_a_write_and_refuses_a_write_without_an_actor(self, session: AsyncSession, seeded: Seeded) -> None:
    target, run = await invoice(session, seeded, "1", "1"), uuid4()
    company_id, records = str(seeded.company_id), [_record("1", "A-1")]
    with pytest.raises(ValueError, match="actor"):
      await apply_fortnox_number_repair(session, company_id, records, dry_run=False)
    result = await apply_fortnox_number_repair(session, company_id, records, dry_run=False, actor=ACTOR, correlation_id=run)
    assert result.correlation_id == str(run)
    assert await number_of(session, target) == "A-1"
    assert await scalar(session, "SELECT actor FROM processing_history WHERE correlation_id = :run", run=run) == ACTOR

  async def test_surfaces_the_repairs_refusal(self, session: AsyncSession, seeded: Seeded) -> None:
    await freeze(session, seeded)
    with pytest.raises(RpcRaise, match="migration-reset source"):
      await apply_fortnox_number_repair(session, str(seeded.company_id), [_record("1", "A-1")], dry_run=True)


class TestRepair:
  async def test_leaves_a_migration_reset_source_alone_without_collecting_anything(self, session: AsyncSession, seeded: Seeded) -> None:
    await store(session, seeded, sealed(raw("1", "A-1")))
    await freeze(session, seeded)
    result = await repair_fortnox_supplier_numbers(session, str(seeded.company_id), dry_run=True, fetch_from_fortnox=False)
    assert (result.status, result.collection, result.changes.rows) == ("frozen", None, [])

  async def test_never_repairs_a_company_whose_records_carry_no_invoice_number(self, session: AsyncSession, seeded: Seeded) -> None:
    await store(session, seeded, sealed(raw("1")), sealed(raw("2", "")))
    await invoice(session, seeded, "1", "1")
    result = await repair_fortnox_supplier_numbers(session, str(seeded.company_id), dry_run=False, fetch_from_fortnox=False, actor=ACTOR)
    assert (result.status, result.changes.counts) == ("field_missing", {})

  async def test_dry_runs_the_collected_records_then_writes_them(self, session: AsyncSession, seeded: Seeded) -> None:
    company_id = str(seeded.company_id)
    await store(session, seeded, sealed(raw("1", "A-1")))
    target = await invoice(session, seeded, "1", "1")
    planned = await repair_fortnox_supplier_numbers(session, company_id, dry_run=True, fetch_from_fortnox=False)
    assert (planned.status, planned.changes.counts) == ("dry_run", {"corrected": 1})
    assert await number_of(session, target) == "1"
    written = await repair_fortnox_supplier_numbers(session, company_id, dry_run=False, fetch_from_fortnox=False, actor=ACTOR)
    assert (written.status, written.changes.counts) == ("repaired", {"corrected": 1})
    assert await number_of(session, target) == "A-1"


class TestRevert:
  @staticmethod
  async def _repaired(session: AsyncSession, c: Seeded, run: UUID) -> UUID:
    target = await invoice(session, c, "1", "1")
    await apply_fortnox_number_repair(session, str(c.company_id), [_record("1", "A-1")], dry_run=False, actor=ACTOR, correlation_id=run)
    return target

  async def test_dry_runs_one_company_and_one_run_without_an_actor(self, session: AsyncSession, seeded: Seeded) -> None:
    run = uuid4()
    target = await self._repaired(session, seeded, run)
    result = await revert_fortnox_number_repair(session, str(seeded.company_id), run, dry_run=True)
    assert (result.counts, result.correlation_id) == ({"reverted": 1}, None)
    assert await number_of(session, target) == "A-1"

  async def test_writes_as_its_actor_refuses_a_write_without_one_and_surfaces_a_refusal(self, session: AsyncSession, seeded: Seeded) -> None:
    company_id, run = str(seeded.company_id), uuid4()
    target = await self._repaired(session, seeded, run)
    with pytest.raises(ValueError, match="actor"):
      await revert_fortnox_number_repair(session, company_id, run, dry_run=False)
    written = await revert_fortnox_number_repair(session, company_id, run, dry_run=False, actor=ACTOR)
    assert written.counts == {"reverted": 1}
    assert written.correlation_id
    assert await number_of(session, target) == "1"
    await freeze(session, seeded)
    with pytest.raises(RpcRaise, match="migration-reset source"):
      await revert_fortnox_number_repair(session, company_id, run, dry_run=True)

  async def test_finds_the_companies_a_run_changed_once_each(self, session: AsyncSession, seeded: Seeded) -> None:
    run, other = uuid4(), await seed_company(session)
    for given in ("1", "2"):
      await invoice(session, seeded, given, given)
    await apply_fortnox_number_repair(
      session, str(seeded.company_id), [_record("1", "A-1"), _record("2", "A-2")], dry_run=False, actor=ACTOR, correlation_id=run
    )
    await self._repaired(session, other, run)
    await self._repaired(session, await seed_company(session), uuid4())
    assert await corrected_companies(session, run) == [str(seeded.company_id), str(other.company_id)]
