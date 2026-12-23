"""Port of src/app/api/reconciliation/bank/mark-opening-balance/__tests__/route.test.ts (9 cases).

The mark_entry_as_opening_balance RPC is import_export's (api.sie.service, a stub until that module lands, RULINGS 14);
the cases replace it as the TS queued the RPC's answer, raising the ported RPCs' error shape (message + sqlstate).
"""

import httpx
import pytest
from api.documents.repository import RpcError
from api.reconciliation.endpoints import opening_balance_error_message
from api.sie import service as sie_service
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder, anonymous, make_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/reconciliation/bank/mark-opening-balance"
JE_ID = "33333333-3333-4333-8333-333333333333"


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  fake = Recorder({"updated": True})
  monkeypatch.setattr(sie_service, "mark_entry_as_opening_balance", fake)
  return fake


class TestMarkOpeningBalanceRoute:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded, rpc: Recorder) -> None:
    res = await anonymous(app, "POST", URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, rpc: Recorder) -> None:
    await make_viewer(session, tenant)
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 403
    assert rpc.calls == []

  async def test_rejects_a_non_uuid_journal_entry_id_with_400(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    res = await client.post(URL, json={"journal_entry_id": "nope"})
    assert res.status_code == 400

  async def test_translates_a_locked_period_rpc_error_to_swedish(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    rpc.result = RpcError("Cannot modify entries in a locked fiscal period")
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert res.json()["error"] == "Perioden är låst. Lås upp perioden innan du ändrar verifikationen."

  async def test_refuses_a_mid_year_verifikat_with_400_and_a_swedish_message(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    """Agent feedback seq 878478."""
    rpc.result = RpcError(
      "Only an entry dated on the first day of its fiscal period can be re-tagged as opening balance (entry date 2026-09-21, period start 2026-01-01)"
    )
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert res.json()["error"] == (
      "Bara en verifikation daterad på räkenskapsårets första dag kan markeras som ingående balans. "
      + "En verifikation under året är en händelse i perioden: koppla den mot banken eller rätta den i stället."
    )

  async def test_names_a_bank_link_as_the_reason_a_verifikat_cannot_be_an_ib(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    rpc.result = RpcError("Entry has linked bank transactions; unlink them before re-tagging as opening balance")
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert res.json()["error"] == (
      "Verifikationen är kopplad till en banktransaktion och kan därför inte vara en ingående balans. Ta bort kopplingen först om den är fel."
    )

  async def test_falls_back_to_a_generic_swedish_400_for_an_unrecognised_rpc_error(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    rpc.result = RpcError("something unexpected")
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert res.json()["error"] == "Kunde inte markera verifikationen som ingående balans."

  async def test_translates_a_missing_verifikat_to_swedish(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    rpc.result = RpcError("Journal entry not found")
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 400
    assert res.json()["error"] == "Verifikationen kunde inte hittas."

  async def test_marks_the_entry_as_opening_balance_via_the_rpc(self, client: httpx.AsyncClient, tenant: Seeded, rpc: Recorder) -> None:
    res = await client.post(URL, json={"journal_entry_id": JE_ID})
    assert res.status_code == 200
    assert res.json()["data"]["updated"] is True
    args, _ = rpc.calls[0]
    assert (args[1], str(args[2])) == (tenant.company_id, JE_ID)


class TestOpeningBalanceErrorMessage:
  """The route's regex ladder, every rung and the fallback (first match wins, case-insensitive)."""

  async def test_maps_each_rpc_message(self) -> None:
    assert opening_balance_error_message("Only Owners and Admins may do this") == "Endast ägare och administratörer kan markera en ingående balans."
    assert opening_balance_error_message("Journal entry not found") == "Verifikationen kunde inte hittas."
    assert (
      opening_balance_error_message("Only manual/import entries") == "Bara manuellt eller importerat bokförda verifikationer kan markeras som ingående balans."
    )
    assert opening_balance_error_message("Only posted entries can be marked") == "Bara bokförda verifikationer kan markeras som ingående balans."
    assert opening_balance_error_message("Entry has no bank/cash account line") == (
      "Verifikationen saknar rad på ett bankkonto (19xx) och kan inte vara en ingående balans."
    )
    assert (
      opening_balance_error_message("Cannot modify entries in a closed fiscal period") == "Perioden är stängd. Öppna perioden innan du ändrar verifikationen."
    )
    assert opening_balance_error_message("boom") == "Kunde inte markera verifikationen som ingående balans."
