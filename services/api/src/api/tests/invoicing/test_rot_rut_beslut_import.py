"""Port of src/lib/invoices/__tests__/rot-rut-beslut-import.test.ts (11): import_rot_rut_beslut_file over real
company settings, begäran, items and invoices, with apply_rot_rut_beslut run for real. Where the TS counted the
mocked client's calls ("no writes"), the case reads the rows back unchanged."""

import copy
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices.rot_rut_beslut_import import import_rot_rut_beslut_file
from api.models.user import User
from api.tests.invoicing.conftest import refuse, upsert_settings
from api.tests.invoicing.test_rot_rut_beslut_and_link_routes import PNR, add_item, make_beslut_file
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from api.tests.parties.owner_fakes import encrypt_personnummer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PNR2 = "193204029064"


async def world(session: AsyncSession, company: UUID, user: User, *, items: bool = True, **request: Any) -> UUID | None:
  """ORG_SETTINGS, makeRequestRow (submitted, 3 000 kr, undecided) and makeItemRow (invoice 96458, the buyer's
  encrypted personnummer)."""
  await upsert_settings(session, company, user.id, org_number="878000-3656")
  await insert_request(session, company, user, **{"name": "ROT 2026-07-02", "status": "submitted", "requested_total": 3000, **request})
  if not items:
    return None
  return await add_item(session, company, user, 3000, invoice_number="96458", deduction_personnummer_encrypted=encrypt_personnummer(PNR))


async def decided_amount(session: AsyncSession, item_id: UUID) -> Any:
  return await session.scalar(text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE id = :id"), {"id": item_id})


class TestImportRotRutBeslutFile:
  async def test_rejects_a_file_whose_utforare_is_another_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    await upsert_settings(session, company, user.id, org_number="556123-4567")
    assert await import_rot_rut_beslut_file(session, company, make_beslut_file()) == {"ok": False, "code": "ROT_RUT_BESLUT_WRONG_COMPANY"}

  async def test_records_the_beslut_on_a_name_matched_request(self, session: AsyncSession, company: UUID, user: User) -> None:
    item = await world(session, company, user)
    result = await import_rot_rut_beslut_file(session, company, make_beslut_file())
    assert (result["ok"], result["imported"]) == (True, 1)
    first = result["results"][0]
    assert (first["status"], first["request_id"], first["decided_total"], first["items_updated"], first["rejected"]) == (
      "imported",
      str(REQUEST_ID),
      2000,
      1,
      False,
    )
    assert f"/api/rot-rut/payout-requests/{REQUEST_ID}/settle" in first["next"]
    # Items and header in one apply.
    row = await request_row(session)
    assert (float(row["decided_total"]), row["skv_referensnummer"], row["status"]) == (2000, "20260000185-01", "submitted")
    assert row["decided_at"] is not None
    assert item is not None
    assert float(await decided_amount(session, item)) == 2000

  async def test_matches_by_personnummer_when_fakturanummer_is_absent(self, session: AsyncSession, company: UUID, user: User) -> None:
    await world(session, company, user)
    file = make_beslut_file()
    file["beslut"][0]["arenden"] = [{"personnummer": PNR, "godkantBelopp": 1500}]
    result = await import_rot_rut_beslut_file(session, company, file)
    assert (result["results"][0]["status"], result["results"][0]["decided_total"]) == ("imported", 1500)

  async def test_flags_a_0_kr_beslut_as_rejected(self, session: AsyncSession, company: UUID, user: User) -> None:
    await world(session, company, user)
    file = make_beslut_file()
    file["beslut"][0]["arenden"] = [{"personnummer": PNR, "fakturanummer": "96458", "godkantBelopp": 0}]
    result = await import_rot_rut_beslut_file(session, company, file)
    first = result["results"][0]
    assert (first["status"], first["decided_total"], first["rejected"]) == ("imported", 0, True)
    assert "next" not in first
    assert (await request_row(session))["status"] == "rejected"

  async def test_is_idempotent_an_already_decided_request_with_the_referensnummer_reports_already_imported(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await world(session, company, user, items=False, skv_referensnummer="20260000185-01", decided_at=datetime(2026, 7, 10, tzinfo=UTC), decided_total=2000)
    result = await import_rot_rut_beslut_file(session, company, make_beslut_file())
    assert result["already_imported"] == 1
    assert (result["results"][0]["status"], result["results"][0]["request_id"]) == ("already_imported", str(REQUEST_ID))

  async def test_errors_on_ambiguous_names_instead_of_guessing(self, session: AsyncSession, company: UUID, user: User) -> None:
    await world(session, company, user, items=False)
    await insert_request(session, company, user, id=uuid4(), name="ROT 2026-07-02", status="submitted")
    result = await import_rot_rut_beslut_file(session, company, make_beslut_file())
    assert result["errors"] == 1
    assert result["results"][0]["status"] == "error"
    assert "entydigt" in result["results"][0]["error"]

  async def test_errors_when_no_active_request_carries_the_name(self, session: AsyncSession, company: UUID, user: User) -> None:
    await world(session, company, user, items=False, name="Annat namn")
    result = await import_rot_rut_beslut_file(session, company, make_beslut_file())
    assert result["results"][0]["status"] == "error"
    assert "Ingen aktiv begäran" in result["results"][0]["error"]

  async def test_applies_nothing_when_an_arende_matches_no_item(self, session: AsyncSession, company: UUID, user: User) -> None:
    item = await world(session, company, user)
    file = make_beslut_file()
    file["beslut"][0]["arenden"] = [
      {"personnummer": PNR, "fakturanummer": "96458", "godkantBelopp": 2000},
      # The second ärende matches nothing in the single-item request.
      {"personnummer": PNR2, "fakturanummer": "9265412", "godkantBelopp": 2000},
    ]
    result = await import_rot_rut_beslut_file(session, company, file)
    assert result["results"][0]["status"] == "error"
    # No writes: the header and the item are as they were.
    row = await request_row(session)
    assert (row["decided_total"], row["decided_at"], row["skv_referensnummer"]) == (None, None, None)
    assert item is not None
    assert await decided_amount(session, item) is None

  async def test_maps_an_apply_failure_to_an_error_outcome(self, session: AsyncSession, company: UUID, user: User) -> None:
    await world(session, company, user)
    async with refuse(session, "rot_rut_payout_request_items", "UPDATE", "apply_rot_rut_beslut: item item-1 not found on request"):
      result = await import_rot_rut_beslut_file(session, company, make_beslut_file())
    assert result["errors"] == 1
    first = result["results"][0]
    assert (first["status"], first["request_id"]) == ("error", str(REQUEST_ID))
    assert "not found" in first["error"]
    # Nothing partially applied.
    assert (await request_row(session))["decided_total"] is None

  async def test_does_not_re_decide_a_request_when_a_later_beslut_shares_the_name_but_not_the_referensnummer(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await world(session, company, user)
    file = make_beslut_file()
    file["beslut"].append(
      {"namn": "ROT 2026-07-02", "referensnummer": "20260000186-01", "arenden": [{"personnummer": PNR, "fakturanummer": "96458", "godkantBelopp": 3000}]}
    )
    result = await import_rot_rut_beslut_file(session, company, file)
    assert (result["imported"], result["errors"]) == (1, 1)
    assert (result["results"][0]["status"], result["results"][0]["decided_total"]) == ("imported", 2000)
    # The second beslut must NOT silently overwrite the first decision: the request is now decided, so name matching
    # finds nothing.
    assert result["results"][1]["status"] == "error"
    assert "Ingen aktiv begäran" in result["results"][1]["error"]
    row = await request_row(session)
    assert (float(row["decided_total"]), row["skv_referensnummer"]) == (2000, "20260000185-01")

  async def test_reports_already_imported_when_the_same_referensnummer_repeats_within_one_file(self, session: AsyncSession, company: UUID, user: User) -> None:
    await world(session, company, user)
    file = make_beslut_file()
    file["beslut"].append(copy.deepcopy(file["beslut"][0]))
    result = await import_rot_rut_beslut_file(session, company, file)
    assert (result["imported"], result["already_imported"]) == (1, 1)
    assert (result["results"][1]["status"], result["results"][1]["request_id"]) == ("already_imported", str(REQUEST_ID))
