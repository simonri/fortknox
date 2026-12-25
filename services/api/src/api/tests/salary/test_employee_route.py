"""Ports of src/app/api/salary/employees/[id]/__tests__/route.test.ts (53 cases) and personnummer-write-guard.test.ts
(4 cases): GET/PATCH/DELETE /salary/employees/{id}.

The TS captured the payload handed to `.update()`; here the stored row is compared before and after the request
(`changes`: the columns whose value moved, `updated_at` aside; None when no UPDATE ran at all, read off updated_at's
trigger and the xmin of the row). A queued PostgREST error is a statement the database refuses: the jämkning CHECK
itself for a legacy incomplete row (the constraint is NOT VALID, so the row is stored with it dropped and re-added
NOT VALID), a trigger raising 23514 with the constraint's message for the race and for another CHECK.
"""

from typing import Annotated, Any
from uuid import UUID

import httpx
import pytest
from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len
from api.models.user import User
from api.salary import employee_endpoints
from api.salary.extra_tax import EXTRA_TAX_ONE_FORM
from api.salary.jamkning_rules import JAMKNING_END_REQUIRED, JAMKNING_ROW_INCOMPLETE
from api.salary.personnummer import decrypt_personnummer
from api.tests.salary.conftest import anonymous, as_viewer, insert_employee, refuse
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

STORED_PNR = "190203040000"
NEW_PNR = "190001010008"

JAMKNING_START_REQUIRED = "Jämkningens startdatum måste anges när jämkningsprocent sätts"
JAMKNING_ORDER = "Jämkningens slutdatum måste vara efter startdatumet"

CHECK_MESSAGE = 'new row for relation "employees" violates check constraint "employees_jamkning_dates_check"'
OTHER_CHECK_MESSAGE = 'new row for relation "employees" violates check constraint "employees_tax_column_check"'


async def _snapshot(session: AsyncSession, employee_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text("SELECT *, xmin::text AS _xmin FROM employees WHERE id = :id"), {"id": employee_id})).mappings().one()
  return dict(row)


def changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any] | None:
  """The columns an UPDATE moved, or None when the row was not written at all (same xmin)."""
  if before["_xmin"] == after["_xmin"]:
    return None
  return {k: after[k] for k in after if k not in ("_xmin", "updated_at") and after[k] != before[k]}


async def employee(session: AsyncSession, company: UUID, user: User, **values: Any) -> UUID:
  base = {
    "first_name": "Test",
    "last_name": "Testsson",
    "employment_type": "employee",
    "salary_type": "monthly",
    "monthly_salary": 30000,
    "f_skatt_status": "a_skatt",
    "is_sidoinkomst": False,
    "tax_table_number": 34,
  }
  return await insert_employee(session, company, user.id, personnummer=STORED_PNR, **{**base, **values})


async def legacy_employee(session: AsyncSession, company: UUID, user: User, **values: Any) -> UUID:
  """A row stored before #2240 with an incomplete beslut: the CHECK is NOT VALID, so it only bites on the next
  UPDATE. Stored with the constraint dropped, then re-added NOT VALID, as on the live database."""
  definition = (
    await session.execute(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'employees_jamkning_dates_check'"))
  ).scalar_one()
  await session.execute(text("ALTER TABLE employees DROP CONSTRAINT employees_jamkning_dates_check"))
  employee_id = await employee(session, company, user, **values)
  await session.execute(text(f"ALTER TABLE employees ADD CONSTRAINT employees_jamkning_dates_check {definition.replace(' NOT VALID', '')} NOT VALID"))
  return employee_id


def _d(value: str) -> Any:
  from datetime import date

  return date.fromisoformat(value)


class TestDelete:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    assert (await anonymous(app, "DELETE", f"/salary/employees/{eid}")).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    await as_viewer(session, company, user)
    assert (await client.delete(f"/salary/employees/{eid}")).status_code == 403

  async def test_soft_deletes_the_employee(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    before = await _snapshot(session, eid)
    res = await client.delete(f"/salary/employees/{eid}")
    assert res.status_code == 200
    assert res.json()["data"] == {"id": str(eid), "is_active": False}
    # Soft delete only (BFL 7 kap retention): the write flips is_active and touches nothing else.
    assert changes(before, await _snapshot(session, eid)) == {"is_active": False}

  async def test_404_when_no_employee_row_matches(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    res = await client.delete("/salary/employees/00000000-0000-4000-8000-000000000001")
    assert res.status_code == 404
    assert res.json()["error"] == "Anställd hittades inte"

  async def test_400_with_the_jamkning_sentence_for_a_legacy_incomplete_row(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await legacy_employee(session, company, user, jamkning_percentage=30, jamkning_valid_from=_d("2025-09-29"), jamkning_valid_to=None)
    res = await client.delete(f"/salary/employees/{eid}")
    assert res.status_code == 400
    assert res.json()["error"] == JAMKNING_END_REQUIRED
    assert "Failing row" not in res.text

  async def test_500_for_any_other_write_error_never_404(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    await refuse(session, "employees", when="BEFORE UPDATE", message=OTHER_CHECK_MESSAGE, errcode="23514")
    res = await client.delete(f"/salary/employees/{eid}")
    assert res.status_code == 500
    assert res.json()["error"] != "Anställd hittades inte"


class TestPersonnummerContract:
  async def test_get_returns_the_mask_and_drops_the_ciphertext(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    stored = (await _snapshot(session, eid))["personnummer"]
    res = await client.get(f"/salary/employees/{eid}")
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["personnummer_masked"] == "19020304-XXXX"
    assert "personnummer" not in data
    assert "personnummer_last4" not in data
    assert STORED_PNR not in res.text
    assert stored not in res.text

  async def test_patch_without_personnummer_leaves_the_ciphertext_untouched(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await employee(session, company, user)
    before = await _snapshot(session, eid)
    res = await client.patch(f"/salary/employees/{eid}", json={"first_name": "Ny"})
    assert res.status_code == 200
    assert changes(before, await _snapshot(session, eid)) == {"first_name": "Ny"}
    data = res.json()["data"]
    assert data["personnummer_masked"] == "19020304-XXXX"
    assert "personnummer" not in data
    assert "personnummer_last4" not in data

  async def test_patch_refuses_a_masked_personnummer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    before = await _snapshot(session, eid)
    res = await client.patch(f"/salary/employees/{eid}", json={"personnummer": "19020304-XXXX"})
    assert res.status_code == 400
    assert changes(before, await _snapshot(session, eid)) is None

  async def test_patch_stores_a_new_personnummer_encrypted(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    res = await client.patch(f"/salary/employees/{eid}", json={"personnummer": NEW_PNR})
    assert res.status_code == 200
    after = await _snapshot(session, eid)
    assert after["personnummer"] != NEW_PNR
    assert decrypt_personnummer(after["personnummer"]) == NEW_PNR
    assert after["personnummer_last4"] == "0008"
    data = res.json()["data"]
    assert data["personnummer_masked"] == "19000101-XXXX"
    assert "personnummer" not in data
    assert "personnummer_last4" not in data
    assert NEW_PNR not in res.text
    assert '"0008"' not in res.text


EMPTY_BESLUT = {"jamkning_percentage": None, "jamkning_valid_from": None, "jamkning_valid_to": None}


class TestJamkningOnPatch:
  async def _patch(self, client: httpx.AsyncClient, session: AsyncSession, eid: UUID, body: dict[str, Any]) -> tuple[httpx.Response, dict | None]:
    before = await _snapshot(session, eid)
    res = await client.patch(f"/salary/employees/{eid}", json=body)
    return res, changes(before, await _snapshot(session, eid))

  async def test_400_percentage_with_explicit_null_start(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **EMPTY_BESLUT)
    res, moved = await self._patch(client, session, eid, {"jamkning_percentage": 20, "jamkning_valid_from": None, "jamkning_valid_to": None})
    assert res.status_code == 400
    assert JAMKNING_START_REQUIRED in res.json()["error"]
    assert moved is None

  async def test_400_only_percentage_sent_and_no_stored_start(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **EMPTY_BESLUT)
    res, moved = await self._patch(client, session, eid, {"jamkning_percentage": 20})
    assert res.status_code == 400
    assert JAMKNING_START_REQUIRED in res.json()["error"]
    assert moved is None

  async def test_400_percentage_with_start_but_no_end(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **EMPTY_BESLUT)
    res, moved = await self._patch(client, session, eid, {"jamkning_percentage": 20, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": None})
    assert res.status_code == 400
    assert JAMKNING_END_REQUIRED in res.json()["error"]
    assert moved is None

  async def test_400_end_before_start_within_the_body(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    res, moved = await self._patch(client, session, eid, {"jamkning_percentage": 20, "jamkning_valid_from": "2026-06-01", "jamkning_valid_to": "2026-01-31"})
    assert res.status_code == 400
    assert moved is None

  async def test_400_new_end_before_stored_start(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, jamkning_percentage=20, jamkning_valid_from=_d("2026-06-01"), jamkning_valid_to=_d("2026-12-31"))
    res, moved = await self._patch(client, session, eid, {"jamkning_valid_to": "2026-01-31"})
    assert res.status_code == 400
    assert JAMKNING_ORDER in res.json()["error"]
    assert moved is None

  async def test_200_writes_percentage_and_both_dates(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **EMPTY_BESLUT)
    res, moved = await self._patch(client, session, eid, {"jamkning_percentage": 20, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": "2026-12-31"})
    assert res.status_code == 200
    assert moved is not None
    assert (float(moved["jamkning_percentage"]), moved["jamkning_valid_from"], moved["jamkning_valid_to"]) == (20, _d("2026-01-01"), _d("2026-12-31"))
    assert res.json()["data"]["jamkning_percentage"] == 20

  async def test_200_clears_a_stored_beslut_with_explicit_nulls(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, jamkning_percentage=20, jamkning_valid_from=_d("2026-01-01"), jamkning_valid_to=_d("2026-12-31"))
    res, moved = await self._patch(client, session, eid, dict(EMPTY_BESLUT))
    assert res.status_code == 200
    assert moved == EMPTY_BESLUT
    assert res.json()["data"]["jamkning_percentage"] is None

  async def test_200_on_an_unrelated_edit_to_a_legacy_row(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # The route's touched gate lets the edit through. The row has a percentage but no dates: the TS mock accepted
    # the write; here the constraint is dropped for the case, as the TS row stood outside it.
    await session.execute(text("ALTER TABLE employees DROP CONSTRAINT employees_jamkning_dates_check"))
    eid = await employee(session, company, user, jamkning_percentage=15, jamkning_valid_from=None, jamkning_valid_to=None)
    res, moved = await self._patch(client, session, eid, {"first_name": "Ny"})
    assert res.status_code == 200
    assert moved == {"first_name": "Ny"}

  async def test_400_umbrella_sentence_when_the_check_catches_the_race(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await employee(session, company, user, **EMPTY_BESLUT)
    await refuse(session, "employees", when="BEFORE UPDATE", message=CHECK_MESSAGE, errcode="23514")
    res, moved = await self._patch(client, session, eid, {"jamkning_valid_to": None})
    assert res.status_code == 400
    assert res.json()["error"] == JAMKNING_ROW_INCOMPLETE
    assert "Failing row" not in res.text
    assert moved is None  # refused: the TS captured the attempted {jamkning_valid_to: null}

  async def test_400_naming_the_missing_date_for_a_legacy_row_edited_elsewhere(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await legacy_employee(session, company, user, jamkning_percentage=15, jamkning_valid_from=_d("2026-01-01"), jamkning_valid_to=None)
    res, moved = await self._patch(client, session, eid, {"first_name": "Ny"})
    assert res.status_code == 400
    assert res.json()["error"] == JAMKNING_END_REQUIRED
    assert moved is None

  async def test_500_for_any_other_database_error(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **EMPTY_BESLUT)
    await refuse(session, "employees", when="BEFORE UPDATE", message=OTHER_CHECK_MESSAGE, errcode="23514")
    res, _ = await self._patch(client, session, eid, {"first_name": "Ny"})
    assert res.status_code == 500
    assert "JAMKNING" not in res.json()["error"]


ENDED = {
  "employment_start": _d("2024-01-15"),
  "employment_end": _d("2026-06-30"),
  "email": "anna@example.test",
  "clearing_number": "6000",
  "bank_account_number": "12345678",
  "vaxa_stod_eligible": False,
  "vaxa_stod_start": None,
}


class TestClearingOptionalFields:
  async def _patch(self, client: httpx.AsyncClient, session: AsyncSession, eid: UUID, body: dict[str, Any]) -> tuple[httpx.Response, dict | None]:
    before = await _snapshot(session, eid)
    res = await client.patch(f"/salary/employees/{eid}", json=body)
    return res, changes(before, await _snapshot(session, eid))

  async def test_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **ENDED)
    before = await _snapshot(session, eid)
    assert (await anonymous(app, "PATCH", f"/salary/employees/{eid}", json={"employment_end": None})).status_code == 401
    assert changes(before, await _snapshot(session, eid)) is None

  async def test_200_writes_null_when_the_slutdatum_is_cleared(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **ENDED)
    res, moved = await self._patch(client, session, eid, {"employment_end": None})
    assert res.status_code == 200
    assert moved == {"employment_end": None}
    assert res.json()["data"]["employment_end"] is None

  async def test_200_clears_contact_and_both_bank_fields(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **ENDED, phone="0701234567")
    res, moved = await self._patch(client, session, eid, {"email": None, "phone": None, "clearing_number": None, "bank_account_number": None})
    assert res.status_code == 200
    assert moved == {"email": None, "phone": None, "clearing_number": None, "bank_account_number": None}

  async def test_400_for_a_malformed_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **ENDED)
    res, moved = await self._patch(client, session, eid, {"employment_end": "30-06-2026"})
    assert res.status_code == 400
    assert moved is None

  async def test_400_for_null_on_a_not_null_column(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **ENDED)
    res, moved = await self._patch(client, session, eid, {"employment_start": None})
    assert res.status_code == 400
    assert moved is None

  async def test_400_clearing_the_monthly_salary_of_a_monthly_employee(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await employee(session, company, user, **ENDED)
    res, moved = await self._patch(client, session, eid, {"monthly_salary": None})
    assert res.status_code == 400
    assert "Månadslön krävs" in res.json()["error"]
    assert moved is None

  async def test_400_clearing_the_vaxa_start_while_the_flag_stays_on(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **{**ENDED, "vaxa_stod_eligible": True, "vaxa_stod_start": _d("2026-01-01")})
    res, moved = await self._patch(client, session, eid, {"vaxa_stod_start": None})
    assert res.status_code == 400
    assert "Växa-stöd" in res.json()["error"]
    assert moved is None

  async def test_400_clearing_only_one_bank_field(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, **ENDED)
    res, moved = await self._patch(client, session, eid, {"bank_account_number": None})
    assert res.status_code == 400
    assert "Kontonummer krävs" in res.json()["error"]
    assert moved is None

  async def test_404_when_no_employee_row_matches(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch("/salary/employees/00000000-0000-4000-8000-000000000001", json={"employment_end": None})
    assert res.status_code == 404
    assert res.json()["error"] == "Anställd hittades inte"


# ── personnummer-write-guard.test.ts ────────────────────────────────────────────────────────────────────────────────


class _LooseUpdateEmployeeSchema(ZodModel):
  """Validates everything except the personnummer shape, so the only remaining guard is the route's own."""

  first_name: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  personnummer: ZString | None = None


class TestPersonnummerWriteGuard:
  @pytest.fixture(autouse=True)
  def _loose_schema(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(employee_endpoints, "UpdateEmployeeSchema", _LooseUpdateEmployeeSchema)

  async def _refused(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, body: dict[str, Any]) -> None:
    eid = await employee(session, company, user)
    before = await _snapshot(session, eid)
    res = await client.patch(f"/salary/employees/{eid}", json=body)
    assert res.status_code == 400
    assert changes(before, await _snapshot(session, eid)) is None

  async def test_rejects_an_empty_string_personnummer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await self._refused(client, session, user, company, {"personnummer": ""})

  async def test_rejects_a_null_personnummer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await self._refused(client, session, user, company, {"personnummer": None})

  async def test_refuses_the_whole_patch(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await self._refused(client, session, user, company, {"first_name": "Ny", "personnummer": ""})

  async def test_rejects_a_masked_personnummer_past_a_loose_schema(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await self._refused(client, session, user, company, {"personnummer": "190203040000-XXXX"})


UNKNOWN = "00000000-0000-4000-8000-000000000001"


async def patch_employee(client: httpx.AsyncClient, session: AsyncSession, eid: UUID, body: dict[str, Any]) -> tuple[httpx.Response, dict | None]:
  before = await _snapshot(session, eid)
  res = await client.patch(f"/salary/employees/{eid}", json=body)
  return res, changes(before, await _snapshot(session, eid))


class TestIsActive:
  """is_active on the route the employee page calls (crm#1133): true reactivates, false is the write DELETE makes."""

  async def test_200_and_writes_is_active_true_and_nothing_else(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, is_active=False)
    res, moved = await patch_employee(client, session, eid, {"is_active": True})
    assert res.status_code == 200
    assert moved == {"is_active": True}
    data = res.json()["data"]
    assert data["is_active"] is True
    # The write response keeps the personnummer contract of every other PATCH.
    assert data["personnummer_masked"] == "19020304-XXXX"
    assert "personnummer" not in data

  async def test_200_and_writes_is_active_false(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, is_active=True)
    res, moved = await patch_employee(client, session, eid, {"is_active": False})
    assert (res.status_code, moved) == (200, {"is_active": False})
    assert res.json()["data"]["is_active"] is False

  async def test_writes_the_flag_together_with_another_field(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, is_active=False)
    res, moved = await patch_employee(client, session, eid, {"is_active": True, "phone": "0700000000"})
    assert (res.status_code, moved) == (200, {"is_active": True, "phone": "0700000000"})

  async def test_leaves_the_flag_out_when_the_patch_does_not_name_it(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, is_active=False)
    res, moved = await patch_employee(client, session, eid, {"phone": "0700000000"})
    assert (res.status_code, moved) == (200, {"phone": "0700000000"})

  async def test_400_for_a_value_that_is_not_a_boolean(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, is_active=False)
    for value in (None, "true"):
      res, moved = await patch_employee(client, session, eid, {"is_active": value})
      assert (res.status_code, moved) == (400, None)

  async def test_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, is_active=False)
    await as_viewer(session, company, user)
    res, moved = await patch_employee(client, session, eid, {"is_active": True})
    assert (res.status_code, moved) == (403, None)

  async def test_404_when_no_employee_row_matches(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(f"/salary/employees/{UNKNOWN}", json={"is_active": True})
    assert (res.status_code, res.json()["error"]) == (404, "Anställd hittades inte")

  async def test_400_with_the_jamkning_sentence_for_a_legacy_incomplete_row(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await legacy_employee(session, company, user, is_active=False, jamkning_percentage=15, jamkning_valid_from=_d("2026-01-01"), jamkning_valid_to=None)
    res, moved = await patch_employee(client, session, eid, {"is_active": True})
    assert (res.status_code, moved) == (400, None)
    assert res.json()["error"] == JAMKNING_END_REQUIRED


class TestExtraTax:
  """Förhöjt skatteavdrag: kronor or a percentage, never both."""

  async def test_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    assert (await anonymous(app, "PATCH", f"/salary/employees/{eid}", json={"extra_tax_percentage": 45})).status_code == 401

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({"extra_tax_amount": 500, "extra_tax_percentage": 45}, id="both forms at once"),
      pytest.param({"extra_tax_amount": 500.5}, id="fractional kronor"),
      pytest.param({"extra_tax_percentage": 101}, id="101 %"),
      pytest.param({"extra_tax_percentage": 0}, id="0 %"),
      pytest.param({"extra_tax_percentage": 33.333}, id="a third decimal"),
    ],
  )
  async def test_400_and_nothing_is_written(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, body: dict[str, Any]) -> None:
    eid = await employee(session, company, user)
    res, moved = await patch_employee(client, session, eid, body)
    assert (res.status_code, moved) == (400, None)

  async def test_400_when_one_form_is_sent_while_the_other_is_stored(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    # The CHECK answers with the same sentence, so it is dropped here: the merged-row rule refuses on its own.
    await session.execute(text("ALTER TABLE employees DROP CONSTRAINT employees_extra_tax_one_form_check"))
    eid = await employee(session, company, user, extra_tax_amount=500)
    res, moved = await patch_employee(client, session, eid, {"extra_tax_percentage": 45})
    assert (res.status_code, moved) == (400, None)
    assert res.json()["error"] == EXTRA_TAX_ONE_FORM

  async def test_400_with_the_same_sentence_when_the_check_catches_a_concurrent_edit(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID
  ) -> None:
    eid = await employee(session, company, user)
    message = 'new row for relation "employees" violates check constraint "employees_extra_tax_one_form_check"'
    await refuse(session, "employees", when="BEFORE UPDATE", message=message, errcode="23514")
    res, _ = await patch_employee(client, session, eid, {"extra_tax_percentage": 45})
    assert (res.status_code, res.json()["error"]) == (400, EXTRA_TAX_ONE_FORM)

  async def test_404_when_the_employee_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/salary/employees/{UNKNOWN}", json={"extra_tax_percentage": 45})).status_code == 404

  async def test_200_and_switches_the_form_in_one_patch(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, extra_tax_amount=500)
    res, moved = await patch_employee(client, session, eid, {"extra_tax_amount": None, "extra_tax_percentage": 45})
    assert (res.status_code, moved) == (200, {"extra_tax_amount": None, "extra_tax_percentage": 45})
    data = res.json()["data"]
    assert (data["extra_tax_amount"], data["extra_tax_percentage"]) == (None, 45)


class TestPersonnelCategory:
  """Personalkategori: the wage series the booking resolves (arbetare 70xx, tjänsteman 72xx). NOT NULL with no clear."""

  async def test_401_when_unauthenticated(self, app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user)
    before = await _snapshot(session, eid)
    assert (await anonymous(app, "PATCH", f"/salary/employees/{eid}", json={"personnel_category": "arbetare"})).status_code == 401
    assert changes(before, await _snapshot(session, eid)) is None

  async def test_200_and_writes_only_the_category(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    eid = await employee(session, company, user, personnel_category="tjansteman")
    res, moved = await patch_employee(client, session, eid, {"personnel_category": "arbetare"})
    assert (res.status_code, moved) == (200, {"personnel_category": "arbetare"})
    assert res.json()["data"]["personnel_category"] == "arbetare"

  @pytest.mark.parametrize("value", [pytest.param("kollektiv", id="an unknown category"), pytest.param(None, id="null (NOT NULL column)")])
  async def test_400_and_nothing_is_written(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, value: str | None) -> None:
    eid = await employee(session, company, user)
    res, moved = await patch_employee(client, session, eid, {"personnel_category": value})
    assert (res.status_code, moved) == (400, None)

  async def test_404_when_no_employee_row_matches(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(f"/salary/employees/{UNKNOWN}", json={"personnel_category": "arbetare"})).status_code == 404
