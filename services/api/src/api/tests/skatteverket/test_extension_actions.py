"""Core's doors to the Skatteverket integration (src/lib/skatteverket/extension-actions.ts, api.integrations.skatteverket), untested
by a file of its own in the TS. The failure copy and the extension-absent answer follow the v1 routes' skatteverket-helpers.test.ts,
which public_api.api.08 ports."""

from typing import Any
from uuid import UUID

import pytest
from api.accounts.ops import LedgerOperationContext
from api.integrations import skatteverket as actions
from api.integrations.registry import extension_registry
from api.skatteverket.extension import skatteverket_extension
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

HU = {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaSkatteavdr": 8200}
SALDO = {
  "nastaAvstamningsdatum": "2026-07-04",
  "senastUppdaterad": "2026-06-01T06:00:00Z",
  "informationstext": [],
  "saldoSkatteverket": 1500,
  "saldoKronofogden": 0,
  "rantaSkatteverket": 0,
  "rantaKronofogden": 0,
  "ocrNummer": "1655600000015",
}


@pytest.fixture
def registered(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Doors:
  monkeypatch.setattr(extension_registry, "get", {"skatteverket": skatteverket_extension}.get)
  return doors


def operation(doors: Doors) -> LedgerOperationContext:
  log: Any = doors.log
  return LedgerOperationContext(doors.session, UUID(doors.company_id), log, UUID(doors.user_id))


async def disconnect(doors: Doors) -> None:
  await doors.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})


class TestWithoutTheIntegration:
  async def test_every_door_answers_extension_disabled_in_its_own_words(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _id: None)
    ctx = operation(doors)
    for outcome in (
      await actions.validate_agi_at_skatteverket(ctx, "huvuduppgift", HU),
      await actions.sync_skattekonto_from_skatteverket(ctx),
      await actions.sync_skattekonto_from_skatteverket(ctx, dry_run=True),
    ):
      assert (outcome.ok, outcome.code, outcome.details) == (False, "EXTENSION_DISABLED", {"extension": "skatteverket"})
      assert outcome.message_sv == "Skatteverket-integrationen är inte aktiverad i denna miljö."
    assert doors.skv.calls == []


class TestValidateAgi:
  async def test_answers_skatteverkets_kontrollsvar(self, registered: Doors) -> None:
    svar = {"status": "INFO", "fel": [{"status": "INFO", "felmeddelande": "Summa skatteavdrag avviker."}, {"status": "OK"}]}
    registered.skv.on("/huvuduppgift/kontrollera", answer(svar))
    outcome = await actions.validate_agi_at_skatteverket(operation(registered), "huvuduppgift", HU)
    assert (outcome.ok, outcome.data) == (True, svar)

  async def test_a_failure_keeps_its_code_sentence_and_details(self, registered: Doors) -> None:
    await disconnect(registered)
    outcome = await actions.validate_agi_at_skatteverket(operation(registered), "huvuduppgift", HU)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SKATTEVERKET_NOT_CONNECTED", {"skv_code": "NOT_CONNECTED"})
    assert outcome.message_sv


class TestSyncSkattekonto:
  async def test_syncs_and_answers_the_summary(self, registered: Doors) -> None:
    registered.skv.on("/transaktioner", answer({"tidigareTransaktioner": [], "kommandeTransaktioner": []}))
    registered.skv.on("/saldo", answer(SALDO))
    outcome = await actions.sync_skattekonto_from_skatteverket(operation(registered))
    assert (outcome.ok, outcome.dry_run) == (True, False)
    assert {k: outcome.data[k] for k in ("booked", "upcoming", "skipped", "saldoSkatteverket")} == {
      "booked": 0,
      "upcoming": 0,
      "skipped": 0,
      "saldoSkatteverket": 1500,
    }

  async def test_a_dry_run_reads_the_connection_and_never_calls_skatteverket(self, registered: Doors) -> None:
    outcome = await actions.sync_skattekonto_from_skatteverket(operation(registered), dry_run=True)
    assert (outcome.ok, outcome.dry_run, outcome.data) == (True, True, None)
    assert outcome.preview == {
      "auth_source": "user",
      "last_synced_at": None,
      "will": "fetch the skattekonto saldo and transactions from Skatteverket and store them; nothing is booked",
    }
    assert registered.skv.calls == []

  @pytest.mark.parametrize("dry_run", [False, True])
  async def test_without_a_connection_both_answer_the_failure(self, registered: Doors, dry_run: bool) -> None:
    await disconnect(registered)
    outcome = await actions.sync_skattekonto_from_skatteverket(operation(registered), dry_run=dry_run)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "SKATTEVERKET_NOT_CONNECTED", {"skv_code": "NOT_CONNECTED"})
    assert registered.skv.calls == []
