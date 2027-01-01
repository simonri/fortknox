"""The skattekonto file and Skatteverket helper operations (src/lib/operations/skattekonto-file.ts, skatteverket-helpers.ts) called as a
door calls them: on real rows, the answers of Skatteverket faked at the transport. Their TS tests go through the v1 routes, which
public_api ports; the rules themselves are covered by tests/import_export/test_skattekonto_file_import.py and tests/skatteverket."""

from base64 import b64encode
from uuid import UUID

import pytest
import pytest_asyncio
from api.integrations.registry import extension_registry
from api.operations.skattekonto_file import IMPORTS_SKATTEKONTO_FILE
from api.operations.skatteverket_helpers import SKATTEKONTO_SYNC, SKATTEVERKET_AGI_VALIDATE_HUVUDUPPGIFT, SKATTEVERKET_AGI_VALIDATE_INDIVIDUPPGIFT
from api.skatteverket.extension import skatteverket_extension
from api.tests.import_export.test_skattekonto_file_parser import MODERN_CSV, MODERN_FILENAME
from api.tests.operations.door import Door
from api.tests.skatteverket.conftest import doors as doors
from api.tests.skatteverket.conftest import world as world
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.test_extension_actions import SALDO
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

HU = {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "summaSkatteavdr": 8200}
IU = {"agRegistreradId": "165560000167", "redovisningsPeriod": "202609", "betalningsmottagarId": "198001019999", "specifikationsnummer": 1}
FILE = {"filename": MODERN_FILENAME, "content_base64": b64encode(MODERN_CSV.encode()).decode(), "confirm_org_number_mismatch": True}


@pytest_asyncio.fixture
async def door(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Door:
  monkeypatch.setattr(extension_registry, "get", {"skatteverket": skatteverket_extension}.get)
  return Door(doors.session, UUID(doors.company_id), UUID(doors.user_id))


async def stored(door: Door) -> tuple[int, int, int]:
  """The company's (file imports, skattekonto rows, verifikat)."""
  counts = ", ".join(
    f"(SELECT count(*) FROM {table} WHERE company_id = :c)" for table in ("skattekonto_file_imports", "skattekonto_transactions", "journal_entries")
  )
  imports, rows, entries = (await door.session.execute(text(f"SELECT {counts}"), {"c": door.company_id})).one()
  return imports, rows, entries


class TestImportTheStatementFile:
  async def test_stores_the_rows_and_books_nothing(self, door: Door) -> None:
    outcome = await door.call(IMPORTS_SKATTEKONTO_FILE, FILE)
    assert outcome.ok is True
    assert {key: outcome.data[key] for key in ("imported", "duplicates", "promoted", "errors", "closing_saldo", "variant", "row_count")} == {
      "imported": 9,
      "duplicates": 0,
      "promoted": 0,
      "errors": 0,
      "closing_saldo": 35087,
      "variant": "csv",
      "row_count": 9,
    }
    assert await stored(door) == (1, 9, 0)

  async def test_a_dry_run_counts_and_writes_nothing(self, door: Door) -> None:
    outcome = await door.call(IMPORTS_SKATTEKONTO_FILE, FILE, dry_run=True)
    assert (outcome.ok, outcome.dry_run, outcome.preview["would_import"]) == (True, True, 9)
    assert await stored(door) == (0, 0, 0)

  async def test_refuses_another_companys_file_until_confirmed(self, door: Door) -> None:
    await door.session.execute(text("UPDATE companies SET org_number = '5560000167' WHERE id = :c"), {"c": door.company_id})
    outcome = await door.call(IMPORTS_SKATTEKONTO_FILE, {**FILE, "confirm_org_number_mismatch": False})
    assert (outcome.ok, outcome.code) == (False, "SKATTEKONTO_FILE_ORG_NUMBER_MISMATCH")
    assert outcome.code in IMPORTS_SKATTEKONTO_FILE.error_codes
    assert await stored(door) == (0, 0, 0)


class TestValidateAnAgiUppgift:
  async def test_answers_the_verdict_with_every_findings_sentence_or_null(self, door: Door, doors: Doors) -> None:
    doors.skv.on("/huvuduppgift/kontrollera", answer({"status": "INFO", "fel": [{"status": "INFO", "felmeddelande": "Avviker."}, {"status": "OK"}]}))
    outcome = await door.call(SKATTEVERKET_AGI_VALIDATE_HUVUDUPPGIFT, HU)
    assert outcome.data == {
      "uppgift": "huvuduppgift",
      "status": "INFO",
      "fel": [{"status": "INFO", "felmeddelande": "Avviker."}, {"status": "OK", "felmeddelande": None}],
    }

  async def test_sends_an_individuppgift_to_its_own_control(self, door: Door, doors: Doors) -> None:
    doors.skv.on("/individuppgift/kontrollera", answer({"status": "OK", "fel": []}))
    outcome = await door.call(SKATTEVERKET_AGI_VALIDATE_INDIVIDUPPGIFT, IU)
    assert outcome.data == {"uppgift": "individuppgift", "status": "OK", "fel": []}

  async def test_answers_a_failure_as_it_is(self, door: Door) -> None:
    await door.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": door.company_id})
    for operation, payload in ((SKATTEVERKET_AGI_VALIDATE_HUVUDUPPGIFT, HU), (SKATTEVERKET_AGI_VALIDATE_INDIVIDUPPGIFT, IU)):
      outcome = await door.call(operation, payload)
      assert (outcome.ok, outcome.code) == (False, "SKATTEVERKET_NOT_CONNECTED")
      assert outcome.code in operation.error_codes


class TestSyncTheSkattekonto:
  async def test_answers_what_it_stored_and_both_balances(self, door: Door, doors: Doors) -> None:
    doors.skv.on("/transaktioner", answer({"tidigareTransaktioner": [], "kommandeTransaktioner": []}))
    doors.skv.on("/saldo", answer({**SALDO, "saldoKronofogden": -25}))
    outcome = await door.call(SKATTEKONTO_SYNC, {})
    data = dict(outcome.data)
    assert data.pop("synced_at")
    assert data == {"booked": 0, "upcoming": 0, "skipped": 0, "saldo_skatteverket": 1500, "saldo_kronofogden": -25}

  async def test_a_dry_run_never_calls_skatteverket(self, door: Door, doors: Doors) -> None:
    outcome = await door.call(SKATTEKONTO_SYNC, {}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert doors.skv.calls == []

  async def test_without_the_integration_the_operation_says_so(self, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extension_registry, "get", lambda _id: None)
    outcome = await door.call(SKATTEKONTO_SYNC, {})
    assert (outcome.ok, outcome.code) == (False, "EXTENSION_DISABLED")
