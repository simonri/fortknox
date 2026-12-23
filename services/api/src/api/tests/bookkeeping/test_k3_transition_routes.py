"""Port of src/app/api/bookkeeping/k3-transition/__tests__/route.test.ts (5): the transition to K3 and its preview and
commit. The transition service is the closing module's and stubbed here; the TS mocked the same functions."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import BookkeepingDatabaseError, K3TransitionBlockedError, K3TransitionInvalidError
from api.closing import k3_transition as service
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

BASE = "/bookkeeping/k3-transition"
PREVIEW = f"{BASE}/preview"
COMMIT = f"{BASE}/commit"
PERIOD_ID = "11111111-1111-4111-8111-111111111111"
STATE = {"transition": None, "committed": False, "period": None, "assets": []}


class PeriodNotFound(Exception):
  code = "PERIOD_NOT_FOUND"


async def test_answers_401_without_a_session_on_every_verb(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  started = answers(monkeypatch, service, "start_k3_transition", STATE)
  committed = answers(monkeypatch, service, "commit_k3_transition_posting", {})
  assert (await anonymous(app, "GET", BASE)).status_code == 401
  assert (await anonymous(app, "POST", BASE, json={"fiscal_period_id": PERIOD_ID})).status_code == 401
  assert (await anonymous(app, "POST", COMMIT, json={})).status_code == 401
  assert started == committed == []


async def test_answers_400_for_a_malformed_body(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  calls = [answers(monkeypatch, service, name, STATE) for name in ("start_k3_transition", "update_k3_transition", "preview_k3_transition")]
  assert (await client.post(BASE, json={"fiscal_period_id": "x"})).status_code == 400
  assert (await client.patch(BASE, json={"relief_rules": ["35.27"]})).status_code == 400
  assert (await client.post(PREVIEW, json={"adjustments": [{"account_number": "17", "amount": 1, "description": "x"}]})).status_code == 400
  assert calls == [[], [], []]


async def test_answers_404_for_a_year_outside_the_company_409_with_the_reason_when_the_transition_is_refused(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  answers(monkeypatch, service, "start_k3_transition", PeriodNotFound("Fiscal period not found"))
  assert (await client.post(BASE, json={"fiscal_period_id": PERIOD_ID})).status_code == 404
  answers(monkeypatch, service, "commit_k3_transition_posting", K3TransitionBlockedError("committed"))
  refused = await client.post(COMMIT, json={})
  assert refused.status_code == 409
  assert error_code(refused) == "K3_TRANSITION_BLOCKED"
  answers(monkeypatch, service, "preview_k3_transition", K3TransitionInvalidError("Konto 5010: ..."))
  invalid = await client.post(PREVIEW, json={})
  assert invalid.status_code == 400
  assert error_code(invalid) == "INVALID_K3_TRANSITION"


async def test_answers_a_transition_voucher_refused_behind_a_lock_as_400_period_locked(
  client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  # Open when the service checked it, locked before the voucher's commit.
  refusal = BookkeepingDatabaseError("commit_k3_transition", "Cannot book the K3 transition in a locked or closed fiscal period", "23514")
  answers(monkeypatch, service, "commit_k3_transition_posting", refusal)
  locked = await client.post(COMMIT, json={})
  assert locked.status_code == 400
  assert error_code(locked) == "PERIOD_LOCKED"


async def test_reads_starts_updates_drops_previews_and_commits_the_transition(
  client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  answers(monkeypatch, service, "get_k3_transition", STATE)
  year = answers(monkeypatch, service, "k3_transition_year", {"framework": "k3"})
  started = answers(monkeypatch, service, "start_k3_transition", STATE)
  updated = answers(monkeypatch, service, "update_k3_transition", STATE)
  deleted = answers(monkeypatch, service, "delete_k3_transition")
  previewed = answers(monkeypatch, service, "preview_k3_transition", {"lines": []})
  committed = answers(monkeypatch, service, "commit_k3_transition_posting", {"entry": None, "preview": {"lines": []}})

  read = await client.get(BASE)
  assert read.status_code == 200
  assert read.json() == {"data": {**STATE, "year": None}}
  assert (await client.get(BASE, params={"fiscal_period_id": PERIOD_ID})).json()["data"]["year"] == {"framework": "k3"}
  assert year == [(company, PERIOD_ID)]
  assert (await client.post(BASE, json={"fiscal_period_id": PERIOD_ID})).status_code == 201
  assert started == [(company, user.id, {"fiscal_period_id": PERIOD_ID})]
  patch = {"deferred_tax_relief": True, "relief_rules": ["35.22"], "changed_principles": "Komponentavskrivning"}
  assert (await client.patch(BASE, json=patch)).status_code == 200
  assert updated == [(company, patch)]
  assert (await client.delete(BASE)).status_code == 200
  assert deleted == [(company,)]

  body = {
    "adjustments": [{"account_number": "1790", "amount": 12_500, "description": "Förutbetald hyra"}],
    "loss_carryforward": {"deficit": 50_000, "reason": "Avtal ger vinst 2026"},
    "manual_items": [],
  }
  assert (await client.post(PREVIEW, json=body)).status_code == 200
  assert previewed == [(company, body)]
  assert (await client.post(COMMIT, json=body)).status_code == 200
  assert committed == [(company, user.id, body)]
