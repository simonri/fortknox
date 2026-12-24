"""The bank feed service tests' world (src/lib/bank-feed/__tests__/service.test.ts).

The TS queued Supabase answers and mocked every library the service calls. Here the rows, the signer on file, the stored
PSU-IDs, the revocation claims, the ledger suggestions, the saved selection and the finalize and supersede RPCs are real; the
provider (Connect), the door, the feed's read and the event bus are stand-ins. `connect.calls` keeps the calls to the bank in
order, so what the TS asked of `invocationCallOrder` is read off it. disconnect_bank_connection is an open stub of another
module: `world.disconnects` does its local half (the row revoked, its consent cleared).
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.auth import bank_session_revocation
from api.auth.bankid_signer import remember_signer_personal_number
from api.auth.resource_psu import remember_connection_psu, stored_connection_psu
from api.cash_accounts import configuration
from api.models.user import User
from api.settings import settings
from api.sie import service as sie_service
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import fetch_row
from api.tests.banking.test_enable_banking_callback_e2e import build_sie_account_rows
from api.tests.banking.test_enable_banking_trigger_sync import Bus
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.transactions import bank_feed_connect, bank_feed_door, bank_feed_feed, bank_feed_service
from api.transactions.bank_feed_errors import BankFeedRefusedError
from api.transactions.operation_context import OperationContext
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = 1791799200000  # 2026-10-12T10:00:00Z
ORIGIN = "https://app.accounted.se"
OWNER = "199001011239"
OTHER = "198001019879"
IBAN = "SE8050000000052131234567"
PRIVATE_IBAN = "SE7750000000056990607246"
SIGNER = {"personalNumber": None, "ipAddress": "203.0.113.1", "userAgent": "UA"}
CHALLENGE = {"approach": "decoupled", "autostartToken": None, "qrData": "bankid.qr", "qrImage": None, "redirectUrl": None}
BANK: dict[str, Any] = {
  "bic": "SWEDSESS",
  "name": "Swedbank",
  "decoupled": True,
  "redirect": False,
  "transactionHistoryMaxDays": 88,
  "extendedTransactionHistoryMaxDays": 760,
  "extendedTransactionHistoryAvailableWindowMinutes": 60,
  "affiliates": [{"id": "08999", "name": "Sparbanken Nord"}],
}
ACCOUNTS: list[dict[str, Any]] = [
  {
    "uid": "ACC003",
    "currency": "SEK",
    "iban": "SE80 5000 0000 0521 3123 4567",
    "bban": "80000052131234567",
    "name": "Företagskonto",
    "usage": "ORGA",
    "ownerName": "Bolaget AB",
    "bankgiro": "5050-1055",
    "plusgiro": None,
    "balance": 1200.5,
    "availableBalance": 1100,
  },
  {
    "uid": "ACC001",
    "currency": "SEK",
    "iban": PRIVATE_IBAN,
    "bban": None,
    "name": "Privatkonto",
    "usage": "PRIV",
    "ownerName": "Anna",
    "bankgiro": None,
    "plusgiro": None,
    "balance": 5,
    "availableBalance": 5,
  },
]
CREATED = {"consentId": "consent-1", "consentStatus": "received", "validUntil": "2027-04-10"}
STARTED = {
  "providerAuthorisationId": "auth-1",
  "method": "qr",
  "state": "pending",
  "challenge": CHALLENGE,
  "failureCode": None,
  "scaStatus": "authenticationStarted",
}
STARTED_2 = {**STARTED, "providerAuthorisationId": "auth-2", "scaStatus": None}


def valid(until: str = "2027-03-29") -> dict[str, Any]:
  return {"state": "valid", "challenge": None, "failureCode": None, "scaStatus": "finalised", "consentStatus": "valid", "validUntil": until}


def progress(state: str = "pending", **over: Any) -> dict[str, Any]:
  return {"state": state, "challenge": None, "failureCode": None, "scaStatus": "started", "consentStatus": None, "validUntil": None, **over}


def redirect_started(url: str, id_: str = "auth-r") -> dict[str, Any]:
  challenge = {**CHALLENGE, "approach": "redirect", "qrData": None, "redirectUrl": url}
  return {**STARTED, "providerAuthorisationId": id_, "method": "redirect", "challenge": challenge, "scaStatus": None}


def quota() -> BankFeedRefusedError:
  return BankFeedRefusedError("Bank connection quota reached for this company", code="CONNECTOR_QUOTA_EXCEEDED", status=403)


def bank_account(uid: str = "ACC003", iban: str | None = IBAN, currency: str = "SEK", **more: Any) -> dict[str, Any]:
  """An account as the bank lists it."""
  return {**ACCOUNTS[0], "uid": uid, "iban": iban, "currency": currency, "bban": None, "usage": None, "balance": None, "availableBalance": None, **more}


def stored(uid: str = "ACC003", iban: str | None = IBAN, *, enabled: bool = True, currency: str = "SEK", **more: Any) -> dict[str, Any]:
  """An account as accounts_data keeps it."""
  return {"uid": uid, "currency": currency, "enabled": enabled, **({"iban": iban} if iban else {}), **more}


class FakeConnect:
  """The adapter as the service sees it. `answers[method]` is one answer, or a list used in order whose last stays; an
  exception is raised."""

  def __init__(self, **answers: Any) -> None:
    self.answers: dict[str, Any] = {
      "banks": {"value": [{"bic": "SWEDSESS", "name": "Swedbank", "logoUrl": None, "decoupled": True, "redirect": None}]},
      "get_bank_details": BANK,
      "create_consent": CREATED,
      "start_consent_signing": STARTED,
      "accounts": {"value": ACCOUNTS},
      "revoke_consent": {"revoked": True},
      **answers,
    }
    self.calls: list[tuple[str, str, Any]] = []

  async def _answer(self, method: str, company_id: str, input_: Any) -> Any:
    self.calls.append((method, company_id, input_))
    answer = self.answers[method]
    if isinstance(answer, list):
      answer = answer.pop(0) if len(answer) > 1 else answer[0]
    if isinstance(answer, BaseException):
      raise answer
    return answer["value"] if isinstance(answer, dict) and set(answer) == {"value"} else answer

  async def banks(self, company_id: str) -> Any:
    return await self._answer("banks", company_id, None)

  async def get_bank_details(self, company_id: str, bic: str) -> Any:
    return await self._answer("get_bank_details", company_id, bic)

  async def create_consent(self, company_id: str, input_: Any) -> Any:
    return await self._answer("create_consent", company_id, input_)

  async def start_consent_signing(self, company_id: str, input_: Any) -> Any:
    return await self._answer("start_consent_signing", company_id, input_)

  async def poll_consent_signing(self, company_id: str, input_: Any) -> Any:
    return await self._answer("poll_consent_signing", company_id, input_)

  async def accounts(self, company_id: str, input_: Any) -> Any:
    return await self._answer("accounts", company_id, input_)

  async def revoke_consent(self, company_id: str, input_: Any) -> Any:
    return await self._answer("revoke_consent", company_id, input_)

  def of(self, method: str) -> list[Any]:
    return [input_ for name, _, input_ in self.calls if name == method]

  @property
  def revoked(self) -> list[str]:
    return [input_["consentId"] for input_ in self.of("revoke_consent")]

  def order(self) -> list[str]:
    return [name for name, _, _ in self.calls]


class World:
  def __init__(self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user, self.company, self.monkeypatch = session, user.id, company, monkeypatch
    self.ctx = OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))
    self.connection_id = str(uuid4())
    self.door: dict[str, Any] = {"ok": False, "reason": "no_connector"}
    self.connect: FakeConnect | None = None
    self.uncovered_pilot: list[str] = []
    self.reaches_uncovered = False
    self.bus = Bus()
    self.sync = AsyncSpy({"ok": True, "imported": 4, "duplicates": 1, "from_date": "2026-10-01", "to_date": "2026-10-12"})
    self.saves: list[list[dict[str, Any]]] = []
    self.save_error: Exception | None = None
    self.revocations: list[tuple[str, str, bool | None]] = []
    self._install()

  @classmethod
  async def create(cls, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> "World":
    """An aktiebolag whose owner has OWNER on file."""
    world = cls(session, user, company, monkeypatch)
    await session.execute(text("UPDATE companies SET org_number = '559538-6219', entity_type = 'aktiebolag' WHERE id = :c"), {"c": company})
    await world.signer_on_file(OWNER)
    return world

  def _install(self) -> None:
    patch = self.monkeypatch.setattr
    real_save = configuration.save_bank_account_selection
    real_claim, real_finish = bank_session_revocation.claim_bank_session_revocation, bank_session_revocation.finish_bank_session_revocation

    async def door(_ctx: Any) -> dict[str, Any]:
      return self.door

    def uncovered(company_id: str) -> bool:
      self.uncovered_pilot.append(company_id)
      return self.reaches_uncovered

    async def save(session: Any, company_id: Any, user_id: Any, connection_id: Any, token: str, selections: Any) -> Any:
      self.saves.append([dict(s) for s in selections])
      if self.save_error is not None:
        raise self.save_error
      return await real_save(session, company_id, user_id, connection_id, token, selections)

    async def claim(session: Any, provider: str, session_id: str) -> Any:
      self.revocations.append((provider, session_id, None))
      return await real_claim(session, provider, session_id)

    async def finish(session: Any, provider: str, session_id: str, token: str, succeeded: bool) -> Any:
      self.revocations.append((provider, session_id, succeeded))
      return await real_finish(session, provider, session_id, token, succeeded)

    async def disconnect(session: AsyncSession, company_id: Any, user_id: Any, connection_id: Any, token: str) -> dict[str, Any]:
      row = await fetch_row(session, "bank_connections", UUID(str(connection_id)))
      await session.execute(text("UPDATE bank_connections SET status = 'revoked', session_id = NULL WHERE id = :id"), {"id": connection_id})
      return {"connection_id": str(connection_id), "session_id": row["session_id"], "bank_name": row["bank_name"], "released_cash_accounts": 1}

    fake_if_stubbed(self.monkeypatch, sie_service, "build_sie_account_rows", build_sie_account_rows)
    patch(settings, "BANKID_ENCRYPTION_KEY", "ab" * 32)
    # The app origin these tests sign from is the canonical one: returns go to it directly (a brand host's would go through
    # the hop).
    patch(settings, "FRONTEND_BASE_URL", ORIGIN)
    patch(bank_feed_door, "open_bank_feed_door", door)
    patch(bank_feed_door, "reaches_uncovered_banks", uncovered)
    patch(bank_feed_connect, "get_bank_feed_connect", lambda: self.connect)
    patch(bank_feed_feed, "run_open_payments_sync", self.sync)
    patch(bank_feed_service, "event_bus", self.bus)
    patch(configuration, "save_bank_account_selection", save)
    patch(configuration, "disconnect_bank_connection", disconnect)
    patch(bank_session_revocation, "claim_bank_session_revocation", claim)
    patch(bank_session_revocation, "finish_bank_session_revocation", finish)

  def use(self, **answers: Any) -> FakeConnect:
    """A connector behind an open door."""
    self.connect = FakeConnect(**answers)
    self.door = {"ok": True, "connect": self.connect}
    return self.connect

  async def signer_on_file(self, number: str | None) -> None:
    await self.session.execute(text("DELETE FROM payment_signers WHERE user_id = :u"), {"u": self.user})
    if number:
      await remember_signer_personal_number(self.session, self.user, number)

  async def created_with(self, connection_id: str, number: str) -> None:
    """The number the connection's consent was created with."""
    await remember_connection_psu(self.session, connection_id=connection_id, company_id=self.company, personal_number=number, source="typed")

  async def kept_number(self, connection_id: str) -> str | None:
    kept = await stored_connection_psu(self.session, connection_id)
    return kept.personal_number if kept else None

  async def entity_type(self, entity_type: str) -> None:
    await self.session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": entity_type, "c": self.company})

  async def add(self, id_: str | None = None, **over: Any) -> str:
    """The TS's row(): a pending Open Payments attempt of this world, `over` on top."""
    values: dict[str, Any] = {
      "id": id_ or self.connection_id,
      "company_id": self.company,
      "user_id": self.user,
      "status": "pending",
      "aggregator": "open_payments",
      "provider": "open_payments",
      "bic": "SWEDSESS",
      "affiliated_aspsp_id": None,
      "psu_type": "business",
      "bank_name": "Swedbank",
      "session_id": "consent-1",
      "authorization_id": "auth-1",
      "consent_expires": "2027-04-10T23:59:59+00:00",
      "accounts_data": None,
      "consent_attempt": {
        "method": "qr",
        "state": "pending",
        "started_at": "2026-10-12T09:59:00Z",
        "listing_only": False,
        "replace_connection_id": None,
        "extended_history_days": 760,
      },
      **over,
    }
    if values["aggregator"] == "enable_banking":
      values["provider"] = "enable_banking"
    casts = {
      "consent_expires": "CAST(CAST(:consent_expires AS text) AS timestamptz)",
      "created_at": "CAST(CAST(:created_at AS text) AS timestamptz)",
      "accounts_data": "CAST(:accounts_data AS jsonb)",
      "consent_attempt": "CAST(:consent_attempt AS jsonb)",
    }
    marks = ", ".join(casts.get(key, f":{key}") for key in values)
    await self.session.execute(text("DELETE FROM bank_connections WHERE id = :id AND status <> 'revoked'"), {"id": values["id"]})
    await self.session.execute(
      text(f"INSERT INTO bank_connections ({', '.join(values)}) VALUES ({marks})"),
      {key: json.dumps(v) if key in ("accounts_data", "consent_attempt") and v is not None else v for key, v in values.items()},
    )
    return values["id"]

  async def enable_banking(self, accounts: list[dict[str, Any]] | None = None, **over: Any) -> str:
    base = {"aggregator": "enable_banking", "status": "active", "bic": None, "authorization_id": None, "consent_attempt": None, "session_id": "eb-sess"}
    return await self.add(str(uuid4()), **{**base, "accounts_data": accounts, **over})

  async def row(self, connection_id: str | None = None) -> dict[str, Any]:
    row = await fetch_row(self.session, "bank_connections", UUID(connection_id or self.connection_id))
    for key in ("accounts_data", "consent_attempt"):
      if isinstance(row[key], str):
        row[key] = json.loads(row[key])
    return row

  async def attempts(self) -> list[dict[str, Any]]:
    ids = await self.session.execute(text("SELECT id FROM bank_connections WHERE company_id = :c AND status = 'pending'"), {"c": self.company})
    return [await self.row(str(id_)) for id_ in ids.scalars()]
