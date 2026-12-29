"""The register import history (ports of src/app/api/import/registers/__tests__/route.test.ts,
registers/[id]/undo/__tests__/route.test.ts and tests/pg/register-import-undo.pg.test.ts). Each undo test records a run as
the import does and undoes it through the route."""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.sie import register_endpoints, register_undo
from api.sie.register_undo import UndoOutcome
from api.tests.invoicing.conftest import insert_invoice
from api.tests.parties.conftest import anonymous, as_viewer, insert_article, insert_customer, insert_row, insert_supplier, row
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/registers"
SMALLEST_ID = "0b9f6c1e-5a43-4c55-9d0a-3f1c2b7e8a10"


async def _run(session: AsyncSession, company: UUID, user_id: UUID, kind: str = "customers", *created: UUID, **values: Any) -> UUID:
  updated = json.dumps(values.pop("updated_rows", []))
  columns = {"company_id": company, "user_id": user_id, "kind": kind, "created_ids": list(created), **values}
  return (
    await session.execute(
      text(
        f"INSERT INTO register_import_runs ({', '.join(columns)}, updated_rows) "
        + f"VALUES ({', '.join(':' + c for c in columns)}, CAST(:updated AS jsonb)) RETURNING id"
      ),
      {**columns, "updated": updated},
    )
  ).scalar_one()


def _change(row_id: UUID, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
  return {"id": str(row_id), "before": before, "after": after}


async def _undo(client: httpx.AsyncClient, run: UUID | str) -> dict[str, Any]:
  response = await client.delete(f"{URL}/{run}/undo")
  assert response.status_code == 200, response.text
  return response.json()["data"]


async def _refusal(client: httpx.AsyncClient, run: UUID | str) -> tuple[int, str]:
  response = await client.delete(f"{URL}/{run}/undo")
  return response.status_code, response.json()["error"]["code"]


async def _audit(session: AsyncSession, run: UUID) -> list[tuple[Any, ...]]:
  found = await session.execute(text("SELECT action, table_name, actor_id, new_state FROM audit_log WHERE record_id = :run"), {"run": run})
  return [tuple(entry) for entry in found]


async def _exists(session: AsyncSession, table: str, row_id: UUID) -> bool:
  return (await session.execute(text(f"SELECT 1 FROM {table} WHERE id = :id"), {"id": row_id})).first() is not None


@pytest.mark.asyncio
class TestList:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", URL)).status_code == 401

  async def test_lists_the_companys_runs_newest_first(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
  ) -> None:
    now = datetime.now(UTC)
    other = await make_company(session, other_user)
    await _run(session, other, user.id)
    old = await _run(session, company, user.id, "articles", created_at=now - timedelta(days=1))
    new = await _run(session, company, user.id, "customers", uuid4(), uuid4(), updated_rows=[_change(uuid4(), {}, {})], created_at=now)
    rows = (await client.get(URL)).json()["data"]
    assert [entry["id"] for entry in rows] == [str(new), str(old)]
    assert {key: value for key, value in rows[0].items() if key not in ("id", "created_at")} == {
      "kind": "customers",
      "created_count": 2,
      "updated_count": 1,
      "undone_at": None,
      "undo_result": None,
    }

  async def test_answers_an_empty_list_without_runs(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get(URL)
    assert (response.status_code, response.json()) == (200, {"data": []})

  async def test_answers_the_list_failure_when_the_read_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE register_import_runs RENAME COLUMN undo_result TO undo_report"))
    response = await client.get(URL)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "REG_IMPORT_LIST_FAILED"


@pytest.mark.asyncio
class TestUndoRoute:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "DELETE", f"{URL}/{SMALLEST_ID}/undo")).status_code == 401

  async def test_refuses_an_id_that_is_no_uuid(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await _refusal(client, "not-a-uuid") == (400, "REG_IMPORT_UNDO_INVALID_ID")

  async def test_answers_404_for_a_run_the_company_does_not_have(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
  ) -> None:
    other = await make_company(session, other_user)
    theirs = await _run(session, other, user.id)
    assert await _refusal(client, theirs) == (404, "REG_IMPORT_UNDO_NOT_FOUND")
    response = await client.delete(f"{URL}/{SMALLEST_ID}/undo")
    assert response.json()["error"]["message"] == "Importen kunde inte hittas."

  async def test_refuses_a_second_undo(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    run = await _run(session, company, user.id, "articles")
    await _undo(client, run)
    assert await _refusal(client, run) == (409, "REG_IMPORT_UNDO_ALREADY_UNDONE")

  async def test_gives_the_draft_sync_ten_seconds_less_than_the_request(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    deadlines: list[float | None] = []

    async def undo(*_args: Any, draft_sync_deadline: float | None = None) -> UndoOutcome:
      deadlines.append(draft_sync_deadline)
      return UndoOutcome(result={"deleted": 0, "restored": 1, "kept": []}, drafts_not_synced=("c1",))

    monkeypatch.setattr(register_endpoints, "now", lambda: 1000.0)
    monkeypatch.setattr(register_undo, "undo_register_import", undo)
    # Drafts the deadline left unsynced do not change the answer.
    assert await _undo(client, SMALLEST_ID) == {"deleted": 0, "restored": 1, "kept": []}
    assert deadlines == [1290.0]


@pytest.mark.asyncio
class TestCreatedRows:
  async def test_deletes_the_unused_and_keeps_what_an_invoice_or_a_deadline_uses(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    unused = await insert_customer(session, company, user.id, name="Oanvänd kund")
    on_invoice = await insert_customer(session, company, user.id, name="Kund med faktura")
    on_deadline = await insert_customer(session, company, user.id, name="Kund med datum")
    earlier = await insert_customer(session, company, user.id, name="Fanns före importen")
    invoice = await insert_invoice(session, company, user.id, customer_id=on_invoice)
    deadline = {"company_id": company, "user_id": user.id, "title": "Avtal", "due_date": date(2026, 12, 1), "customer_id": on_deadline}
    await insert_row(session, "deadlines", deadline)
    run = await _run(session, company, user.id, "customers", unused, on_invoice, on_deadline, uuid4())

    result = await _undo(client, run)

    assert result == {
      "deleted": 1,
      "restored": 0,
      "kept": [
        {"id": str(on_deadline), "name": "Kund med datum", "reason": "referenced", "referenced_by": ["deadlines"]},
        {"id": str(on_invoice), "name": "Kund med faktura", "reason": "referenced", "referenced_by": ["invoices"]},
      ],
    }
    assert [await _exists(session, "customers", id_) for id_ in (unused, on_invoice, on_deadline, earlier)] == [False, True, True, True]
    assert (await row(session, "invoices", invoice))["customer_id"] == on_invoice
    recorded = await row(session, "register_import_runs", run)
    assert (recorded["undone_at"] is not None, recorded["undone_by"], recorded["undo_result"]) == (True, user.id, result)
    assert await _audit(session, run) == [("DELETE", "customers", user.id, {"deleted": 1, "kept": 2})]

  async def test_logs_an_undo_that_kept_every_row_as_an_update_of_the_run(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    used = await insert_customer(session, company, user.id)
    await insert_invoice(session, company, user.id, customer_id=used)
    run = await _run(session, company, user.id, "customers", used)
    assert (await _undo(client, run))["deleted"] == 0
    assert await _audit(session, run) == [("UPDATE", "register_import_runs", user.id, {"deleted": 0, "kept": 1})]

  async def test_keeps_an_article_on_an_invoice_row_and_a_supplier_matched_in_the_inbox(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    used_article = await insert_article(session, company, user.id)
    free_article = await insert_article(session, company, user.id, name="Skruv")
    invoice = await insert_invoice(session, company, user.id)
    await insert_row(session, "invoice_items", {"invoice_id": invoice, "description": "Konsulttimme", "article_id": used_article})
    used_supplier = await insert_supplier(session, company, user.id)
    free_supplier = await insert_supplier(session, company, user.id, name="Ny leverantör")
    await insert_row(session, "invoice_inbox_items", {"company_id": company, "user_id": user.id, "matched_supplier_id": used_supplier})

    articles = await _undo(client, await _run(session, company, user.id, "articles", used_article, free_article))
    suppliers = await _undo(client, await _run(session, company, user.id, "suppliers", used_supplier, free_supplier))

    assert (articles["deleted"], suppliers["deleted"]) == (1, 1)
    assert [(k["id"], k["referenced_by"]) for k in articles["kept"]] == [(str(used_article), ["invoice_items"])]
    assert [(k["id"], k["referenced_by"]) for k in suppliers["kept"]] == [(str(used_supplier), ["invoice_inbox_items"])]
    assert not await _exists(session, "articles", free_article)
    assert not await _exists(session, "suppliers", free_supplier)


@pytest.mark.asyncio
class TestWhoMayUndo:
  async def test_any_member_who_may_write(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User) -> None:
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    run = await _run(session, company, other_user.id, "customers", await insert_customer(session, company, other_user.id))
    assert (await _undo(client, run))["deleted"] == 1
    assert (await row(session, "register_import_runs", run))["undone_by"] == user.id

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    run = await _run(session, company, user.id, "customers", await insert_customer(session, company, user.id))
    await as_viewer(session, company, user)
    assert (await client.delete(f"{URL}/{run}/undo")).status_code == 403
    assert (await row(session, "register_import_runs", run))["undone_at"] is None

  @pytest.mark.parametrize("actor", ["viewer", "invoicer", "outsider", "archived"])
  async def test_the_undo_itself_refuses_an_actor_without_write_access(
    self, session: AsyncSession, company: UUID, user: User, other_user: User, actor: str
  ) -> None:
    created = await insert_customer(session, company, user.id)
    run = await _run(session, company, user.id, "customers", created)
    acting = user.id
    if actor == "outsider":
      acting = other_user.id
    elif actor == "archived":
      await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})
    else:
      await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c"), {"r": actor, "c": company})
    outcome = await register_undo.undo_register_import(session, company, str(run), acting)
    assert (outcome.code, outcome.result) == ("REG_IMPORT_UNDO_FORBIDDEN", None)
    assert await _exists(session, "customers", created)


@pytest.mark.asyncio
class TestUpdatedRows:
  async def test_restores_only_what_the_import_changed_and_keeps_a_row_edited_again(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Imported: name and e-mail. Edited by hand since: the phone.
    restored = await insert_customer(session, company, user.id, name="Nya AB", email="ny@ab.se", phone="08-2")
    edited = await insert_customer(session, company, user.id, name="Ändrad för hand")
    changes = [
      _change(restored, {"name": "Gamla AB", "email": None}, {"name": "Nya AB", "email": "ny@ab.se"}),
      _change(edited, {"name": "Gammal"}, {"name": "Importerad"}),
      _change(uuid4(), {"name": "Borttagen sedan"}, {"name": "X"}),
    ]
    run = await _run(session, company, user.id, updated_rows=changes)

    assert await _undo(client, run) == {
      "deleted": 0,
      "restored": 1,
      "kept": [{"id": str(edited), "name": "Ändrad för hand", "reason": "changed_since_import"}],
    }
    card = await row(session, "customers", restored)
    assert (card["name"], card["email"], card["phone"]) == ("Gamla AB", None, "08-2")
    assert (await row(session, "customers", edited))["name"] == "Ändrad för hand"
    assert await _audit(session, run) == [("UPDATE", "customers", user.id, {"restored": 1, "kept": 1})]

  async def test_keeps_a_row_whose_old_value_is_taken_and_compares_numbers_by_value(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    renumbered = await insert_article(session, company, user.id, name="Skruv M8", article_number="A-2")
    await insert_article(session, company, user.id, name="Ny artikel", article_number="A-1")
    repriced = await insert_article(session, company, user.id, price_excl_vat=120.50)
    changes = [
      _change(renumbered, {"article_number": "A-1"}, {"article_number": "A-2"}),
      _change(repriced, {"price_excl_vat": 100}, {"price_excl_vat": 120.5}),
    ]
    result = await _undo(client, await _run(session, company, user.id, "articles", updated_rows=changes))
    assert result["restored"] == 1
    assert result["kept"] == [{"id": str(renumbered), "name": "Skruv M8", "reason": "conflict"}]
    assert (await row(session, "articles", renumbered))["article_number"] == "A-2"
    assert (await row(session, "articles", repriced))["price_excl_vat"] == 100

  async def test_never_writes_identity_columns_or_unknown_keys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, other_user: User
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, name="Ny leverantör")
    before = {"name": "Gammal leverantör", "company_id": str(uuid4()), "user_id": str(other_user.id), "no_such_column": 1}
    after = {"name": "Ny leverantör", "company_id": str(company), "user_id": str(user.id), "no_such_column": 2}
    result = await _undo(client, await _run(session, company, user.id, "suppliers", updated_rows=[_change(supplier, before, after)]))
    assert result["restored"] == 1
    stored = await row(session, "suppliers", supplier)
    assert (stored["name"], stored["company_id"], stored["user_id"]) == ("Gammal leverantör", company, user.id)

  @pytest.mark.parametrize("imported", ["before the invoice", "after the invoice", "between the invoice and its sending"])
  async def test_keeps_a_row_an_invoice_has_used_since(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, imported: str
  ) -> None:
    customer = await insert_customer(session, company, user.id, name="Importerat namn")
    invoice = await insert_invoice(session, company, user.id, customer_id=customer)
    if imported == "between the invoice and its sending":
      # Only updated_at is past the run.
      await session.execute(text("UPDATE invoices SET created_at = now() - interval '2 hours' WHERE id = :id"), {"id": invoice})
    now = (await session.execute(text("SELECT now()"))).scalar_one()
    ran = now + timedelta(minutes=1) if imported == "after the invoice" else now - timedelta(hours=1)
    changes = [_change(customer, {"name": "Gammalt namn"}, {"name": "Importerat namn"})]
    result = await _undo(client, await _run(session, company, user.id, updated_rows=changes, created_at=ran))
    if imported == "after the invoice":
      assert result == {"deleted": 0, "restored": 1, "kept": []}
      assert (await row(session, "customers", customer))["name"] == "Gammalt namn"
    else:
      kept = {"id": str(customer), "name": "Importerat namn", "reason": "used_since_import", "referenced_by": ["invoices"]}
      assert result == {"deleted": 0, "restored": 0, "kept": [kept]}
      assert (await row(session, "customers", customer))["name"] == "Importerat namn"

  async def test_links_a_restored_org_number_back_to_its_own_party(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id, name="Kund AB", org_number="5564300142")
    party = (await row(session, "customers", customer))["party_id"]
    await session.execute(text("UPDATE customers SET org_number = '5560125790' WHERE id = :id"), {"id": customer})
    assert (await row(session, "customers", customer))["party_id"] != party
    changes = [_change(customer, {"org_number": "5564300142"}, {"org_number": "5560125790"})]
    await _undo(client, await _run(session, company, user.id, updated_rows=changes))
    stored = await row(session, "customers", customer)
    assert (stored["org_number"], stored["party_id"]) == ("5564300142", party)

  async def test_moves_the_open_drafts_back_with_a_restored_customer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    customer = await insert_customer(session, company, user.id)
    now = (await session.execute(text("SELECT now()"))).scalar_one()
    draft = await insert_invoice(session, company, user.id, customer_id=customer)
    changes = [_change(customer, {"customer_type": "non_eu_business", "country": "US"}, {"customer_type": "swedish_business", "country": "SE"})]
    await _undo(client, await _run(session, company, user.id, updated_rows=changes, created_at=now + timedelta(minutes=1)))
    assert (await row(session, "invoices", draft))["vat_treatment"] == "export"
