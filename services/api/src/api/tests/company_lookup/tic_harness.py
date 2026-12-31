"""Lens as the tests see it: `fetch` answers with what is set, and the budget's database is the test's session."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from api.common import fetch as fetch_module
from api.common.db.postgres import AsyncSessionMaker
from api.company_lookup.tic import tic_client
from api.settings import settings
from sqlalchemy.ext.asyncio import AsyncSession

PROXY_URL = "https://proxy.example.com/api/tic/proxy"


class Lens:
  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []
    self.answers: list[httpx.Response | Exception] = []

  def answer(self, status: int, body: Any = None, *, reason: str | None = None) -> None:
    """Queue an answer; the last one repeats."""
    extensions = {"reason_phrase": reason.encode()} if reason else {}
    self.answers.append(httpx.Response(status, content=body if isinstance(body, str) else json.dumps(body), extensions=extensions))

  def fail(self, error: Exception) -> None:
    self.answers.append(error)

  async def fetch(self, url: str, init: Any = None) -> httpx.Response:
    self.calls.append((url, dict(init or {})))
    answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
    if isinstance(answer, Exception):
      raise answer
    return httpx.Response(answer.status_code, content=answer.content, extensions=answer.extensions)

  @property
  def endpoints(self) -> list[str]:
    return [unquote(url.removeprefix(f"{PROXY_URL}?endpoint=")) for url, _ in self.calls]


@pytest.fixture
def lens(monkeypatch: pytest.MonkeyPatch) -> Lens:
  lens = Lens()
  monkeypatch.setattr(fetch_module, "fetch", lens.fetch)
  monkeypatch.setattr(settings, "TIC_API_PROXY_URL", PROXY_URL)
  monkeypatch.setattr(settings, "TIC_API_PROXY_SECRET", "")
  monkeypatch.setattr(tic_client, "_proxy_cache", {})
  return lens


def sessions_of(session: AsyncSession) -> AsyncSessionMaker:
  """A sessionmaker that hands out the test's own session."""

  @asynccontextmanager
  async def make() -> AsyncIterator[AsyncSession]:
    yield session

  return make  # type: ignore[return-value]


def company_document(**overrides: Any) -> dict[str, Any]:
  return {
    "companyId": 42,
    "registrationNumber": "5560360793",
    # Newest decided first, so a särskilt företagsnamn registered after the firma precedes the legal name.
    "names": [
      {"nameOrIdentifier": "Brand Name", "companyNamingType": "particularName"},
      {"nameOrIdentifier": "Test AB", "companyNamingType": "legalName"},
    ],
    "legalEntityType": "AB",
    "registrationDate": 1_769_990_400,  # 2026-02-02
    "mostRecentRegisteredAddress": {"streetAddress": "Storgatan 1", "postalCode": "111 22", "city": "Stockholm"},
    "isRegisteredForFTax": True,
    "isRegisteredForVAT": True,
    "isCeased": False,
    "activityStatus": "isActive",
    "sniCodes": [{"rank": 1, "sni_2007Code": "62010", "sni_2007Name": "Dataprogrammering", "sni_2007Section": "J"}],
    "bankAccounts": [{"accountNumber": "1234567", "bankAccountType": "bankgiro"}],
    "emailAddresses": [{"emailAddress": "info@test.se", "emailAddressType": "general"}],
    "phoneNumbers": [{"phoneNumberFormatted": "08-1234567", "e164PhoneNumber": "+4681234567"}],
    "mostRecentFinancialSummary": {"periodStart": 1_704_067_200, "periodEnd": 1_735_603_200},  # 2024-01-01 to 2024-12-31
    **overrides,
  }
