"""Port of src/lib/import/__tests__/register-runs.test.ts: what a register import records of itself, and its undo as a
service. The undo through its route is in test_register_import_history.py."""

import json
import time
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.sie import register_undo
from api.sie.register_runs import RegisterKind, Row, diff_updated_rows, record_register_import_run, snapshot_rows_for_undo
from api.sie.register_undo import undo_register_import
from api.tests.invoicing.conftest import insert_invoice
from api.tests.parties.conftest import insert_customer, insert_supplier, row
from api.tests.tenancy.conftest import make_company
from pytest_mock import MockerFixture
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


async def _runs(session: AsyncSession) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT id::text AS id, company_id, user_id, kind, created_ids, updated_rows FROM register_import_runs"))
  return [dict(run) for run in found.mappings()]


@pytest.mark.asyncio
class TestRecord:
  async def _record(self, session: AsyncSession, company: UUID, user: User, kind: RegisterKind, log: Any, **rows: Any) -> str | None:
    rows = {"created": [], "updated": [], "before": {}} | rows
    return await record_register_import_run(session, company, user.id, kind, log=log, **rows)

  async def test_the_created_ids_for_the_company_and_the_user(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    created = [uuid4(), uuid4()]
    run = await self._record(session, company, user, "customers", mocker.Mock(), created=[{"id": str(id_)} for id_ in created])
    assert await _runs(session) == [{"id": run, "company_id": company, "user_id": user.id, "kind": "customers", "created_ids": created, "updated_rows": []}]

  async def test_a_run_that_only_updated(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    supplier = str(uuid4())
    before = {supplier: {"id": supplier, "name": "Gammalt namn", "email": "a@b.se"}}
    updated = [{"id": supplier, "name": "Nytt namn", "email": "a@b.se"}]
    run = await self._record(session, company, user, "suppliers", mocker.Mock(), updated=updated, before=before)
    [stored] = await _runs(session)
    assert (stored["id"], stored["created_ids"]) == (run, [])
    assert stored["updated_rows"] == [{"id": supplier, "before": {"name": "Gammalt namn"}, "after": {"name": "Nytt namn"}}]

  async def test_nothing_when_nothing_was_created_or_changed(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    same = {"id": "a1", "name": "Samma"}
    assert await self._record(session, company, user, "articles", mocker.Mock(), updated=[same], before={"a1": same}) is None
    assert await _runs(session) == []

  async def test_a_failed_insert_is_logged_and_does_not_fail_the_import(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    await session.execute(text("ALTER TABLE register_import_runs RENAME COLUMN created_ids TO made_ids"))
    log = mocker.Mock()
    assert await self._record(session, company, user, "suppliers", log, created=[{"id": str(uuid4())}]) is None
    log.error.assert_called_once()
    # The import's own transaction goes on.
    assert (await session.execute(text("SELECT count(*) FROM register_import_runs"))).scalar_one() == 0


class TestDiff:
  BEFORE: dict[str, Row] = {
    "c1": {
      "id": "c1",
      "company_id": "co",
      "name": "Gamla AB",
      "email": None,
      "phone": "08-1",
      "invoice_email_cc_addresses": ["a@b.se"],
      "updated_at": "2026-10-01T00:00:00Z",
      "party_id": "p1",
    },
    "c2": {"id": "c2", "name": "Oförändrad", "email": "x@y.se"},
  }

  def test_keeps_the_changed_fields_but_never_identity_timestamps_or_the_party(self) -> None:
    after = self.BEFORE["c1"] | {"name": "Nya AB", "email": "ny@ab.se", "updated_at": "2026-10-03T00:00:00Z", "party_id": "p2"}
    changed = {"id": "c1", "before": {"name": "Gamla AB", "email": None}, "after": {"name": "Nya AB", "email": "ny@ab.se"}}
    assert diff_updated_rows(self.BEFORE, set(), [after]) == [changed]

  def test_leaves_out_unchanged_rows_and_rows_the_run_created(self) -> None:
    assert diff_updated_rows(self.BEFORE, {"c1"}, [{"id": "c1", "name": "Nya AB"}, self.BEFORE["c2"]]) == []

  def test_counts_a_row_matched_twice_once(self) -> None:
    updated = [{"id": "c2", "name": name, "email": "x@y.se"} for name in ("Första", "Andra")]
    assert diff_updated_rows(self.BEFORE, set(), updated) == [{"id": "c2", "before": {"name": "Oförändrad"}, "after": {"name": "Andra"}}]


@pytest.mark.asyncio
class TestSnapshot:
  async def test_nothing_when_duplicates_are_skipped(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id)
    assert await snapshot_rows_for_undo(session, company, "customers", update_duplicates=False) == {}

  async def test_every_row_of_the_companys_register(self, session: AsyncSession, company: UUID, user: User, other_user: User) -> None:
    a, b = [await insert_customer(session, company, user.id, name=name) for name in ("A", "B")]
    other = await make_company(session, other_user)
    await insert_customer(session, other, other_user.id)
    snapshot = await snapshot_rows_for_undo(session, company, "customers", update_duplicates=True)
    assert {id_: values["name"] for id_, values in snapshot.items()} == {str(a): "A", str(b): "B"}

  async def test_only_the_given_ids(self, session: AsyncSession, company: UUID, user: User) -> None:
    a, _b = [await insert_customer(session, company, user.id, name=name) for name in ("A", "B")]
    ids = [str(a), *(str(uuid4()) for _ in range(449))]
    assert list(await snapshot_rows_for_undo(session, company, "customers", ids, update_duplicates=True)) == [str(a)]

  async def test_nothing_for_no_ids(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id)
    assert await snapshot_rows_for_undo(session, company, "customers", [], update_duplicates=True) == {}


def _change(row_id: UUID, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
  return {"id": str(row_id), "before": before, "after": after}


@pytest.mark.asyncio
class TestUndo:
  async def _run(
    self, session: AsyncSession, company: UUID, user: User, *changes: dict[str, Any], kind: str = "customers", created: tuple[UUID, ...] = ()
  ) -> str:
    """A run recorded after every row in the transaction was written, so that none counts as used since."""
    now = (await session.execute(text("SELECT now()"))).scalar_one()
    inserted = await session.execute(
      text("""
        INSERT INTO register_import_runs (company_id, user_id, kind, created_ids, updated_rows, created_at)
        VALUES (:c, :u, :kind, :created, CAST(:updated AS jsonb), :at) RETURNING id::text
      """),
      {"c": company, "u": user.id, "kind": kind, "created": list(created), "updated": json.dumps(changes), "at": now + timedelta(minutes=1)},
    )
    return inserted.scalar_one()

  async def test_not_found_in_another_company(self, session: AsyncSession, company: UUID, user: User, other_user: User) -> None:
    theirs = await self._run(session, await make_company(session, other_user), other_user)
    assert (await undo_register_import(session, company, theirs, user.id)).code == "REG_IMPORT_UNDO_NOT_FOUND"

  async def test_already_undone_without_undoing_again(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    run = await self._run(session, company, user)
    assert (await undo_register_import(session, company, run, user.id)).code is None
    undo = mocker.patch.object(register_undo, "undo_register_import_rows")
    assert (await undo_register_import(session, company, run, user.id)).code == "REG_IMPORT_UNDO_ALREADY_UNDONE"
    undo.assert_not_called()

  async def test_answers_the_report_with_the_caller_as_actor(self, session: AsyncSession, company: UUID, user: User) -> None:
    created = [await insert_customer(session, company, user.id) for _ in range(3)]
    updated = await insert_customer(session, company, user.id, name="Nytt")
    run = await self._run(session, company, user, _change(updated, {"name": "Gammalt"}, {"name": "Nytt"}), created=tuple(created))
    outcome = await undo_register_import(session, company, run, user.id)
    assert (outcome.code, outcome.result) == (None, {"deleted": 3, "restored": 1, "kept": []})
    by = await session.execute(text("SELECT undone_by FROM register_import_runs WHERE id = CAST(:id AS uuid)"), {"id": run})
    assert by.scalar_one() == user.id

  async def test_answers_each_refusal_of_the_undo_with_its_code(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    run = await self._run(session, company, user)
    assert (await undo_register_import(session, company, run, uuid4())).code == "REG_IMPORT_UNDO_FORBIDDEN"
    # Undone, or gone, between the lookup and the undo's own lock.
    refusals = [register_undo._UndoRefused(code, "x") for code in ("REG_IMPORT_UNDO_NOT_FOUND", "REG_IMPORT_UNDO_ALREADY_UNDONE")]
    timeout = DBAPIError("", {}, Exception("canceling statement due to statement timeout"))
    mocker.patch.object(register_undo, "undo_register_import_rows", side_effect=[*refusals, timeout])
    outcomes = [await undo_register_import(session, company, run, user.id) for _ in range(3)]
    assert [outcome.code for outcome in outcomes] == ["REG_IMPORT_UNDO_NOT_FOUND", "REG_IMPORT_UNDO_ALREADY_UNDONE", "REG_IMPORT_UNDO_FAILED"]
    assert [outcome.error for outcome in outcomes] == [*refusals, timeout]

  async def test_moves_the_drafts_of_only_the_customers_it_restored_to_another_vat_status(
    self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture
  ) -> None:
    imported = {"customer_type": "swedish_business", "country": "SE"}
    german = {"vat_number": "DE123456789", "vat_number_validated": True}
    restored = await insert_customer(session, company, user.id, **imported, **german)
    phoned = await insert_customer(session, company, user.id, **imported, phone="08-123456")
    kept = await insert_customer(session, company, user.id, name="Kept AB", customer_type="non_eu_business")
    drafts = [await insert_invoice(session, company, user.id, customer_id=customer, moms_ruta="05") for customer in (restored, phoned, kept)]
    was = {"customer_type": "eu_business", "country": "DE"}
    run = await self._run(
      session,
      company,
      user,
      _change(restored, was, imported),
      _change(phoned, {"phone": None}, {"phone": "08-123456"}),
      _change(kept, {"customer_type": "eu_business"}, {"customer_type": "swedish_business"}),
    )
    sync = mocker.spy(register_undo, "sync_draft_vat_headers_for_changed_customers")
    outcome = await undo_register_import(session, company, run, user.id)
    assert outcome.result is not None
    assert [(entry["id"], entry["reason"]) for entry in outcome.result["kept"]] == [(str(kept), "changed_since_import")]
    # A kept row was not restored: it is not handed on.
    assert [change.id for change in sync.call_args.args[2]] == [str(restored), str(phoned)]
    headers = [((stored := await row(session, "invoices", draft))["vat_treatment"], stored["moms_ruta"]) for draft in drafts]
    assert headers == [("reverse_charge", "39"), ("standard_25", "05"), ("standard_25", "05")]

  async def test_restores_a_customer_that_has_no_open_draft(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    from api.invoices import sync_draft_vat_headers

    customer = await insert_customer(session, company, user.id)
    run = await self._run(session, company, user, _change(customer, {"customer_type": "eu_business"}, {"customer_type": "swedish_business"}))
    synced = mocker.spy(sync_draft_vat_headers, "sync_draft_vat_headers_for_customer")
    outcome = await undo_register_import(session, company, run, user.id)
    assert (outcome.result, outcome.drafts_not_synced) == ({"deleted": 0, "restored": 1, "kept": []}, ())
    synced.assert_not_called()

  async def test_names_the_customers_a_passed_deadline_left(self, session: AsyncSession, company: UUID, user: User) -> None:
    changed = await insert_customer(session, company, user.id)
    phoned = await insert_customer(session, company, user.id, phone="08-123456")
    draft = await insert_invoice(session, company, user.id, customer_id=changed)
    before = (await row(session, "invoices", draft))["vat_treatment"]
    run = await self._run(
      session,
      company,
      user,
      _change(changed, {"customer_type": "non_eu_business"}, {"customer_type": "swedish_business"}),
      _change(phoned, {"phone": None}, {"phone": "08-123456"}),
    )
    outcome = await undo_register_import(session, company, run, user.id, draft_sync_deadline=time.time() - 1)
    # Undone either way; the other changed no VAT field.
    assert (outcome.result, outcome.drafts_not_synced) == ({"deleted": 0, "restored": 2, "kept": []}, (str(changed),))
    assert (await row(session, "invoices", draft))["vat_treatment"] == before

  async def test_touches_no_drafts_for_a_supplier_import(self, session: AsyncSession, company: UUID, user: User, mocker: MockerFixture) -> None:
    supplier = await insert_supplier(session, company, user.id, country="SE")
    run = await self._run(session, company, user, _change(supplier, {"country": "DE"}, {"country": "SE"}), kind="suppliers")
    sync = mocker.spy(register_undo, "sync_draft_vat_headers_for_changed_customers")
    outcome = await undo_register_import(session, company, run, user.id)
    assert outcome.result == {"deleted": 0, "restored": 1, "kept": []}
    sync.assert_not_called()

  async def test_failed_when_the_lookup_fails(self, session: AsyncSession, company: UUID, user: User) -> None:
    run = await self._run(session, company, user)
    await session.execute(text("ALTER TABLE register_import_runs RENAME COLUMN updated_rows TO changed_rows"))
    outcome = await undo_register_import(session, company, run, user.id)
    assert (outcome.code, outcome.error is not None) == ("REG_IMPORT_UNDO_FAILED", True)
