"""Approved work against Skatteverket: declarations put up for signing, skattekonto rows, VAT periods marked filed. Ports of
src/lib/pending-operations/__tests__/{skatteverket-executors,skattekonto-book-executor,vat-filing-executors}.test.ts."""

from typing import Any

import pytest
from api.agent.pending.commit import skatteverket
from api.tests.agent.commit_world import KEY, CommitWorld
from api.tests.agent.conftest import Calls
from api.vat.filing_record_store import list_vat_filings

pytestmark = pytest.mark.asyncio

VAT = {"period_type": "monthly", "year": 2026, "period": 5}
AGI = {"salary_run_id": "run-1"}


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  """The registered integration's services; empty is an integration without them."""
  offered: dict[str, Calls] = {}

  class Integration:
    @property
    def services(self) -> dict[str, Any]:
      return offered

  class Registry:
    def get(self, extension_id: str) -> Any:
      return Integration() if extension_id == "skatteverket" else None

  monkeypatch.setattr(skatteverket, "extension_registry", Registry())
  return offered


class TestSubmit:
  @pytest.mark.parametrize(
    ("operation_type", "params", "name"), [("submit_vat_declaration", VAT, "commitSubmitVatDeclaration"), ("submit_agi", AGI, "commitSubmitAgi")]
  )
  async def test_waits_for_the_signature(self, world: CommitWorld, services: dict[str, Calls], operation_type: str, params: dict[str, Any], name: str) -> None:
    services[name] = Calls({"ok": True, "signing_url": "https://skv.example/sign", "regenerated": True, "note": "Underlaget byggdes om"})
    data = await world.done(operation_type, params)
    assert data == {"signing_url": "https://skv.example/sign", "regenerated": True, "note": "Underlaget byggdes om", "status": "awaiting_signature"}
    assert services[name].seen[0][0][1:] == (str(world.tenant.user_id), str(world.company), params)

  async def test_without_the_integration_the_operation_waits(self, world: CommitWorld, services: dict[str, Calls]) -> None:
    for operation_type, params in (("submit_vat_declaration", VAT), ("submit_agi", AGI), ("book_skattekonto_rows", {"ids": ["r1"]})):
      assert (await world.approve(operation_type, params)).refusal == (503, "EXTENSION_DISABLED", "pending")

  async def test_a_recoverable_failure_waits_and_names_no_personnummer(self, world: CommitWorld, services: dict[str, Calls]) -> None:
    failure = {"ok": False, "recoverable": True, "code": "SKV_UNAVAILABLE", "http_status": 503, "error": "Svarar inte för 19850101-2384"}
    services["commitSubmitAgi"] = Calls(failure)
    approved = await world.approve("submit_agi", AGI)
    assert approved.refusal == (503, "SKV_UNAVAILABLE", "pending")
    assert "2384" not in approved.result["error"]

  async def test_a_refusal_rejects_it_with_skatteverkets_own_answer(self, world: CommitWorld, services: dict[str, Calls]) -> None:
    report = {"kontroller": [{"fält": "FK011", "text": "Fel för 198501012384"}]}
    refusal = {"ok": False, "code": "AGI_KONTROLL_FAILED", "http_status": 422, "error": "Kontrollen underkände", "details": report}
    services["commitSubmitAgi"] = Calls(refusal)
    approved = await world.approve("submit_agi", AGI)
    assert approved.refusal == (422, "AGI_KONTROLL_FAILED", "rejected")
    (kontroll,) = approved.result["data"]["kontroller"]
    assert (kontroll["fält"], "198501012384" in kontroll["text"]) == ("FK011", False)

  async def test_missing_params_never_reach_the_integration(self, world: CommitWorld, services: dict[str, Calls]) -> None:
    for operation_type, params in (("submit_vat_declaration", {"year": 2026}), ("submit_agi", {}), ("book_skattekonto_rows", {"ids": []})):
      assert (await world.approve(operation_type, params)).refusal == (400, None, "rejected")


def booked(*rows: dict[str, Any]) -> dict[str, Any]:
  succeeded = sum(1 for row in rows if row["ok"])
  return {"ok": True, "results": list(rows), "summary": {"total": len(rows), "succeeded": succeeded, "failed": len(rows) - succeeded}}


class TestBookSkattekontoRows:
  GOOD = {"id": "r1", "ok": True, "journal_entry_id": "je-1"}
  BAD = {"id": "r2", "ok": False, "error_message": "Raden är redan bokförd."}

  @pytest.mark.parametrize(
    ("params", "handed"),
    [
      ({"ids": ["r1", "r2"]}, {"ids": ["r1", "r2"]}),
      ({"transaction_id": "r1"}, {"ids": ["r1"]}),
      (
        {"transaction_id": "r1", "allow_duplicate": True, "duplicate_reason": "Två inbetalningar"},
        {"ids": ["r1"], "allow_duplicate_ids": ["r1"], "duplicate_reason": "Två inbetalningar"},
      ),
      ({"ids": ["r1", "r2"], "allow_duplicate_ids": ["r2"]}, {"ids": ["r1", "r2"], "allow_duplicate_ids": ["r2"]}),
    ],
  )
  async def test_both_staged_shapes(self, world: CommitWorld, services: dict[str, Calls], params: dict[str, Any], handed: dict[str, Any]) -> None:
    services["commitBookSkattekontoRows"] = Calls(booked(self.GOOD))
    data = await world.done("book_skattekonto_rows", params)
    assert data == {"results": [self.GOOD], "summary": {"total": 1, "succeeded": 1, "failed": 0}}
    assert services["commitBookSkattekontoRows"].seen[0][0][1:] == (str(world.tenant.user_id), str(world.company), handed)

  async def test_a_part_of_the_batch_is_a_success_and_none_is_not(self, world: CommitWorld, services: dict[str, Calls]) -> None:
    services["commitBookSkattekontoRows"] = Calls(booked(self.GOOD, self.BAD))
    assert (await world.done("book_skattekonto_rows", {"ids": ["r1", "r2"]}))["summary"]["failed"] == 1
    services["commitBookSkattekontoRows"] = Calls(booked(self.BAD))
    approved = await world.approve("book_skattekonto_rows", {"ids": ["r2"]})
    assert (approved.refusal, approved.result["error"]) == ((409, None, "rejected"), "Raden är redan bokförd.")

  @pytest.mark.parametrize(("recoverable", "left"), [(True, "pending"), (False, "rejected")])
  async def test_the_services_refusal(self, world: CommitWorld, services: dict[str, Calls], recoverable: bool, left: str) -> None:
    refusal = {"ok": False, "code": "SKATTEKONTO_X", "http_status": 503, "error": "Nej", "recoverable": recoverable}
    services["commitBookSkattekontoRows"] = Calls(refusal)
    assert (await world.approve("book_skattekonto_rows", {"ids": ["r1"]})).refusal == (503, "SKATTEKONTO_X", left)


class TestVatFilings:
  """mark_vat_period_filed and unmark_vat_period_filed: registered operations behind the same approval."""

  PERIOD = {"period_type": "monthly", "year": 2026, "period": 5}

  async def filed(self, world: CommitWorld) -> list[Any]:
    records = await list_vat_filings(world.session, world.company)
    return [(r["period_type"], r["year"], r["period"], r["filed_on"], r["source"]) for r in records]

  async def test_marks_a_period_filed_and_takes_it_back(self, world: CommitWorld) -> None:
    await world.done("mark_vat_period_filed", {**self.PERIOD, "filed_on": "2026-06-12"}, commit_method="api_key", actor=KEY)
    assert await self.filed(world) == [("monthly", 2026, 5, "2026-06-12", "manual")]
    await world.done("unmark_vat_period_filed", self.PERIOD)
    assert await self.filed(world) == []

  async def test_refuses_a_day_ahead_and_an_impossible_period(self, world: CommitWorld) -> None:
    ahead = await world.approve("mark_vat_period_filed", {**self.PERIOD, "filed_on": "2099-01-01"})
    assert (ahead.result["http_status"], bool(ahead.result["code"]), bool(ahead.result["error"]), ahead.row["status"]) == (400, True, True, "rejected")
    yearly = {"period_type": "yearly", "year": 2026, "period": 2, "filed_on": "2026-06-12"}
    assert (await world.approve("mark_vat_period_filed", yearly)).refusal[0::2] == (400, "rejected")
    assert await self.filed(world) == []
