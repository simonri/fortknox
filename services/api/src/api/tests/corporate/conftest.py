"""Shared fixtures for the corporate tests: the signed-in user's own aktiebolag, inside the Bolaget rollout.

Accounted's route tests mocked the session, the company, the role, the gate and the service behind the route. Here the first
four are the real ones on rows of the test's own; the service functions are replaced as the TS replaced them."""

from typing import Any

import httpx
import pytest
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.settings import settings
from api.tests.bookkeeping.conftest import _session_door as _session_door
from api.tests.bookkeeping.conftest import viewer_company as viewer_company
from api.tests.tenancy.conftest import company as company


@pytest.fixture(autouse=True)
def rollout(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "*")


def outside_the_rollout(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
  monkeypatch.setattr(settings, "BOLAGET_REGISTERS_COMPANY_IDS", "")


def done(data: Any, *, created: bool | None = None, warnings: list[dict[str, str]] | None = None) -> OperationOutcome:
  return OperationOutcome(ok=True, data=data, created=created, warnings=warnings or [])


def preview(data: Any) -> OperationOutcome:
  return OperationOutcome(ok=True, dry_run=True, preview=data)


def refused(code: str, message_sv: str | None = None, details: Any = None) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, message_sv=message_sv, details=details)


async def status(client: httpx.AsyncClient, method: str, url: str, json: Any = None) -> int:
  return (await client.request(method, url, json=json)).status_code
