"""The skattekonto sync's tests: one company on real rows, Skatteverket's two answers faked at the HTTP call, and the sync's log, events
and settings writes recorded."""

import dataclasses
import json
from datetime import date
from decimal import Decimal
from typing import Any, Self
from uuid import UUID

import pytest
from api.common.js_json import js_stringify, to_js_value
from api.common.logger import create_test_logger
from api.events.bus import event_bus
from api.integrations.types import ExtensionContext
from api.skatteverket import skattekonto_sync
from api.skatteverket.api_client import SkvAuth
from api.skatteverket.skattekonto_sync import SKATTEKONTO_SKIPPED_ROWS_KEY, SkattekontoSyncResult, sync_skattekonto
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.skatteverket.doors import Doors
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text as sql_text

SALDO = "/saldo"
TRANSAKTIONER = "/transaktioner"


def booked(skv_id: int | None, day: str, amount: float, words: str) -> dict[str, Any]:
  return {
    "transaktionsidentitet": skv_id,
    "transaktionsdatum": day,
    "ranteberakningsdatum": day,
    "transaktionstext": words,
    "beloppSkatteverket": amount,
    "beloppKronofogden": 0,
  }


def upcoming(day: str, amount: float, words: str) -> dict[str, Any]:
  return {**booked(None, day, amount, words), "forfallodatum": day}


def without(tx: dict[str, Any], *names: str) -> dict[str, Any]:
  return {name: value for name, value in tx.items() if name not in names}


def answers(world: World, *tidigare: dict[str, Any], kommande: tuple[dict[str, Any], ...] = (), saldo: float = 500) -> None:
  world.skv.on(SALDO, answer({"saldoSkatteverket": saldo, "saldoKronofogden": 0}))
  world.skv.on(TRANSAKTIONER, answer({"tidigareTransaktioner": list(tidigare), "kommandeTransaktioner": list(kommande)}))


class _RecordingSettings:
  """The company's real extension_data, with the written values kept in order."""

  def __init__(self, settings: Any) -> None:
    self._settings = settings
    self.writes: list[tuple[str, Any]] = []

  async def get(self, key: str | None = None) -> Any:
    return await self._settings.get(key)

  async def set(self, key: str, value: Any) -> None:
    self.writes.append((key, json.loads(js_stringify(to_js_value(value)))))
    await self._settings.set(key, value)

  async def clear(self, key: str) -> None:
    await self._settings.clear(key)


class Syncing:
  def __init__(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    self.doors = doors
    self.world = doors.world
    self.session = doors.session
    self.company_id = doors.company_id
    self.settings = _RecordingSettings(doors.context().settings)
    self.records: list[Any] = []
    self.bus: list[Any] = []

    async def emit(event: Any, *, session: Any) -> None:
      self.bus.append(event)

    monkeypatch.setattr(event_bus, "emit", emit)
    monkeypatch.setattr(skattekonto_sync, "log", create_test_logger("skattekonto-sync", self.records))

  @classmethod
  def open(cls, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Self:
    syncing = cls(doors, monkeypatch)
    syncing.answers()
    return syncing

  def answers(self, *tidigare: dict[str, Any], kommande: tuple[dict[str, Any], ...] = (), saldo: float = 500) -> None:
    answers(self.world, *tidigare, kommande=kommande, saldo=saldo)

  def context(self, user_id: UUID | None = None) -> ExtensionContext:
    return dataclasses.replace(self.doors.context(user_id), settings=self.settings)  # type: ignore[arg-type]

  async def sync(self, auth: SkvAuth | None = None, *, user_id: UUID | None = None, **options: Any) -> SkattekontoSyncResult:
    return await sync_skattekonto(self.context(user_id), auth, **options)

  async def period(self, start: date, end: date) -> None:
    await insert_fiscal_period(self.session, self.world.user.id, UUID(self.company_id), period_start=start, period_end=end, name=str(start))

  async def stored(self, row_id: str, tx: dict[str, Any], key: str, **columns: Any) -> str:
    """A row an earlier sync or a statement file left."""
    values = {
      "transaktionsdatum": date.fromisoformat(tx["transaktionsdatum"]),
      "transaktionstext": tx["transaktionstext"],
      "belopp_skatteverket": Decimal(str(tx["beloppSkatteverket"])),
      "status": "booked",
      "source": "file_import",
    } | columns
    return await self.world.insert("skattekonto_transactions", id=UUID(row_id), company_id=self.company_id, dedup_key=key, **values)

  async def rows(self) -> list[dict[str, Any]]:
    result = await self.session.execute(
      sql_text("SELECT * FROM skattekonto_transactions WHERE company_id = :c ORDER BY transaktionsdatum, dedup_key"), {"c": self.company_id}
    )
    return [dict(row) for row in result.mappings()]

  async def ids(self) -> dict[str, str]:
    """The stored rows' ids by dedup key."""
    return {row["dedup_key"]: str(row["id"]) for row in await self.rows()}

  @property
  def announced(self) -> list[Any]:
    """The rows announced as upcoming."""
    return [event.payload for event in self.doors.emit.events if event.type == "skattekonto.transaction.upcoming"]

  @property
  def traces(self) -> list[Any]:
    """The skipped-row trace, each time it was written."""
    return [value for key, value in self.settings.writes if key == SKATTEKONTO_SKIPPED_ROWS_KEY]

  def warnings(self, message: str) -> list[Any]:
    return [record for record in self.records if (record["level"], record["msg"]) == ("warn", message)]

  async def value(self, key: str) -> Any:
    return await self.world.extension_value(self.company_id, key)
