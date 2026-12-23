"""Ports of the account-keyed route tests under src/app/api/reconciliation/accounts/__tests__/:

- route.test.ts (14 cases): accounts list, status, items, links, settlements, unlink, ignore;
- residual-route.test.ts (4 cases);
- signoff-route.test.ts (9 cases).

As in the TS the services are replaced (on the modules the routes call) and the wrapper (auth, company, write guard)
is real.
"""

from typing import Any

import httpx
import pytest
from api.reconciliation import accounts, actions, items, residual, signoff, signoff_store
from api.reconciliation.actions import MatchPairsResult
from api.reconciliation.residual import ReconciliationResidualError
from api.reconciliation.signoff import ReconciliationSignoffError
from api.skatteverket.service import SkattekontoLinkError
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder, anonymous, make_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROW = "22222222-2222-4222-8222-222222222222"
ENTRY = "33333333-3333-4333-8333-333333333333"
ENTRY_2 = "44444444-4444-4444-8444-444444444444"
CASH = "55555555-5555-4555-8555-555555555555"


class Queue(Recorder):
  """A vi.fn() with mockResolvedValueOnce / mockRejectedValueOnce: queued answers first, then `result`."""

  def __init__(self, result: Any = None) -> None:
    super().__init__(result)
    self.queued: list[Any] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    value = self.queued.pop(0) if self.queued else self.result
    if isinstance(value, BaseException):
      raise value
    return value


class Mocks:
  def __init__(self) -> None:
    self.list_accounts = Queue([{"account_key": "skattekonto"}])
    self.status = Queue({"account_key": "skattekonto", "bridge": []})
    self.items = Queue({"items": [], "count": 0, "total_count": 0, "has_more": False, "older_unmatched_count": 0})
    self.match = Queue(MatchPairsResult(dry_run=False, considered=1))
    self.unmatch = Queue({"external_id": ROW, "previous_journal_entry_id": ENTRY})
    self.ignore = Queue({"external_id": ROW, "is_ignored": True})
    self.residual = Queue({"dry_run": False, "residual_journal_entry_id": "res-1", "residual_amount": -10, "applied": [], "skipped": []})
    self.sign = Queue({"dry_run": False, "signoff": {"id": "77777777-7777-4777-8777-777777777777", "through_date": "2026-07-31"}})
    self.reopen = Queue({"id": "77777777-7777-4777-8777-777777777777", "reopened_at": "2026-08-24T08:00:00Z"})
    self.list_signoffs = Queue([{"id": "77777777-7777-4777-8777-777777777777", "through_date": "2026-07-31"}])


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Mocks:
  m = Mocks()
  monkeypatch.setattr(accounts, "list_reconciliation_accounts", m.list_accounts)
  monkeypatch.setattr(accounts, "get_account_status", m.status)
  monkeypatch.setattr(items, "list_account_items", m.items)
  monkeypatch.setattr(actions, "match_pairs", m.match)
  monkeypatch.setattr(actions, "unmatch_link", m.unmatch)
  monkeypatch.setattr(actions, "set_item_ignored", m.ignore)
  monkeypatch.setattr(residual, "book_residual_and_link", m.residual)
  monkeypatch.setattr(signoff, "sign_off_account", m.sign)
  monkeypatch.setattr(signoff, "reopen_signoff", m.reopen)
  monkeypatch.setattr(signoff_store, "list_signoffs", m.list_signoffs)
  return m


class TestDashboardReconciliationRoutes:
  """route.test.ts."""

  async def test_401_when_unauthenticated(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "GET", "/reconciliation/accounts")
    assert res.status_code == 401

  async def test_lists_accounts_forwarding_the_window_and_with_status(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.get("/reconciliation/accounts?date_from=2026-01-01&date_to=2026-08-20&with_status=false")
    assert res.status_code == 200
    assert len(res.json()["data"]["accounts"]) == 1
    args, kwargs = mocks.list_accounts.calls[0]
    assert args[1] == tenant.company_id
    assert kwargs == {"window_from": "2026-01-01", "window_to": "2026-08-20", "with_status": False}

  async def test_status_404s_an_invalid_key_and_a_missing_account(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    assert (await client.get("/reconciliation/accounts/1930")).status_code == 404
    mocks.status.queued.append(None)
    assert (await client.get("/reconciliation/accounts/skattekonto")).status_code == 404
    res = await client.get("/reconciliation/accounts/skattekonto?date_from=2026-07-01")
    assert res.status_code == 200
    args, kwargs = mocks.status.calls[-1]
    assert (args[1], args[2]) == (tenant.company_id, "skattekonto")
    assert kwargs == {"window_from": "2026-07-01", "window_to": None}

  async def test_items_validates_the_bucket_and_forwards_paging(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    assert (await client.get("/reconciliation/accounts/skattekonto/items?bucket=x")).status_code == 400
    res = await client.get("/reconciliation/accounts/skattekonto/items?bucket=proposed&limit=10&offset=20")
    assert res.status_code == 200
    args, kwargs = mocks.items.calls[0]
    assert (args[1], args[2]) == (tenant.company_id, "skattekonto")
    assert (kwargs["bucket"], kwargs["limit"], kwargs["offset"]) == ("proposed", 10, 20)

  async def test_links_requires_write_validates_the_body_and_forwards_dry_run(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    invalid = await client.post("/reconciliation/accounts/skattekonto/links", json={"pairs": []})
    assert invalid.status_code == 400
    res = await client.post(
      "/reconciliation/accounts/skattekonto/links", json={"pairs": [{"external_ids": [ROW], "journal_entry_ids": [ENTRY]}], "dry_run": True}
    )
    assert res.status_code == 200
    args, kwargs = mocks.match.calls[0]
    assert (args[1], args[2], args[3]) == (tenant.company_id, tenant.user_id, "skattekonto")
    assert args[4] == {"pairs": [{"external_ids": [ROW], "journal_entry_ids": [ENTRY]}]}
    assert kwargs == {"dry_run": True}
    await make_viewer(session, tenant)
    forbidden = await client.post("/reconciliation/accounts/skattekonto/links", json={"use_proposals": True})
    assert forbidden.status_code == 403

  async def test_links_forwards_a_bank_1_to_n_pair_and_rejects_a_single_allocation(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    """#1553."""
    pair = {
      "external_ids": [ROW],
      "journal_entry_ids": [ENTRY, ENTRY_2],
      "allocations": [{"journal_entry_id": ENTRY, "amount": -500}, {"journal_entry_id": ENTRY_2, "amount": -300}],
    }
    res = await client.post(f"/reconciliation/accounts/bank:{CASH}/links", json={"pairs": [pair]})
    assert res.status_code == 200
    args, kwargs = mocks.match.calls[0]
    assert args[3:] == (f"bank:{CASH}", {"pairs": [pair]})
    assert kwargs == {"dry_run": False}
    invalid = await client.post(
      f"/reconciliation/accounts/bank:{CASH}/links", json={"pairs": [{**pair, "allocations": [{"journal_entry_id": ENTRY, "amount": -800}]}]}
    )
    assert invalid.status_code == 400

  async def test_unlink_and_ignore_call_the_service_with_the_ids(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    deleted = await client.delete(f"/reconciliation/accounts/skattekonto/links/{ROW}")
    assert deleted.status_code == 200
    args, _ = mocks.unmatch.calls[0]
    assert args[1:] == (tenant.company_id, tenant.user_id, "skattekonto", ROW)
    ignored = await client.post(f"/reconciliation/accounts/skattekonto/items/{ROW}/ignore", json={"ignored": False})
    assert ignored.status_code == 200
    args, _ = mocks.ignore.calls[0]
    assert args[1:] == (tenant.company_id, "skattekonto", ROW, False, tenant.user_id)

  async def test_links_forwards_set_confidence_threshold_and_rejects_one_above_1(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    """crm#1668."""
    url = f"/reconciliation/accounts/bank:{CASH}/links"
    res = await client.post(url, json={"use_proposals": True, "set_confidence_threshold": 0.9})
    assert res.status_code == 200
    args, kwargs = mocks.match.calls[0]
    assert args[1:] == (tenant.company_id, tenant.user_id, f"bank:{CASH}", {"use_proposals": True, "set_confidence_threshold": 0.9})
    assert kwargs == {"dry_run": False}
    assert (await client.post(url, json={"use_proposals": True, "set_confidence_threshold": 1.5})).status_code == 400

  async def test_koppla_bort_on_a_bank_row_booked_from_itself_answers_its_swedish_refusal(
    self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks
  ) -> None:
    """PH 194: not a 500."""
    sv = "Transaktionen är bokförd med verifikatet, inte bara kopplad till det, så kopplingen kan inte tas bort."
    mocks.unmatch.queued.append(SkattekontoLinkError(sv, "LINK_IS_BOOKING"))
    res = await client.delete(f"/reconciliation/accounts/bank:{CASH}/links/{ROW}")
    assert res.status_code == 400
    assert res.json() == {"error": sv, "code": "LINK_IS_BOOKING"}


SETTLEMENT_ID = "66666666-6666-4666-8666-666666666666"
LEDGER_ONLY = {"pairs": [{"journal_entry_ids": [ENTRY, ENTRY_2]}]}


class TestLinksWithoutAnOutsideRow:
  """route.test.ts: verifikat settled against each other (crm#1074)."""

  URL = f"/reconciliation/accounts/bank:{CASH}/links"

  async def test_401_when_unauthenticated_403_for_a_viewer(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    assert (await anonymous(app, "POST", self.URL, json=LEDGER_ONLY)).status_code == 401
    await make_viewer(session, tenant)
    assert (await client.post(self.URL, json=LEDGER_ONLY)).status_code == 403
    assert mocks.match.calls == []

  async def test_400_for_one_verifikat_with_no_outside_row(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    for pair in ({"journal_entry_ids": [ENTRY]}, {"external_ids": [], "journal_entry_ids": [ENTRY]}, {"external_ids": [], "journal_entry_ids": []}):
      assert (await client.post(self.URL, json={"pairs": [pair]})).status_code == 400
    assert mocks.match.calls == []

  async def test_404_for_a_malformed_account_key_and_an_unknown_account(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    assert (await client.post("/reconciliation/accounts/bank:nope/links", json=LEDGER_ONLY)).status_code == 404
    assert mocks.match.calls == []
    mocks.match.queued.append(None)
    assert (await client.post(self.URL, json=LEDGER_ONLY)).status_code == 404

  async def test_forwards_two_verifikat_with_external_ids_defaulting_to_empty(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    settlement = {
      "settlement_id": SETTLEMENT_ID,
      "account_number": "1930",
      "entries": [
        {"journal_entry_id": ENTRY, "voucher_series": "A", "voucher_number": 12, "entry_date": "2026-03-18", "amount": -1250},
        {"journal_entry_id": ENTRY_2, "voucher_series": "A", "voucher_number": 31, "entry_date": "2026-04-21", "amount": 1250},
      ],
    }
    mocks.match.result = MatchPairsResult(dry_run=False, considered=1, settled=[settlement])
    res = await client.post(self.URL, json=LEDGER_ONLY)
    assert res.status_code == 200
    args, kwargs = mocks.match.calls[0]
    forwarded = (tenant.company_id, tenant.user_id, f"bank:{CASH}", {"pairs": [{"external_ids": [], "journal_entry_ids": [ENTRY, ENTRY_2]}]})
    assert args[1:] == forwarded
    assert kwargs == {"dry_run": False}
    assert res.json()["data"]["settled"] == [settlement]
    assert res.json()["data"]["applied"] == []

    await client.post(self.URL, json={"pairs": [{"external_ids": [], "journal_entry_ids": [ENTRY, ENTRY_2]}], "dry_run": True})
    args, kwargs = mocks.match.calls[-1]
    assert args[1:] == forwarded
    assert kwargs == {"dry_run": True}

  async def test_delete_with_the_settlement_id_undoes_it(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.unmatch.result = {
      "external_id": SETTLEMENT_ID,
      "previous_journal_entry_id": None,
      "settlement_id": SETTLEMENT_ID,
      "journal_entry_ids": [ENTRY, ENTRY_2],
    }
    res = await client.delete(f"{self.URL}/{SETTLEMENT_ID}")
    assert res.status_code == 200
    args, _ = mocks.unmatch.calls[0]
    assert args[1:] == (tenant.company_id, tenant.user_id, f"bank:{CASH}", SETTLEMENT_ID)
    assert res.json()["data"]["settlement_id"] == SETTLEMENT_ID
    assert res.json()["data"]["journal_entry_ids"] == [ENTRY, ENTRY_2]
    assert (await client.delete(f"{self.URL}/not-a-uuid")).status_code == 404
    mocks.unmatch.queued.append(None)
    assert (await client.delete(f"{self.URL}/{SETTLEMENT_ID}")).status_code == 404


RESIDUAL_KEY = "bank:11111111-1111-4111-8111-111111111111"
RESIDUAL_URL = f"/reconciliation/accounts/{RESIDUAL_KEY}/residual"
T1 = "22222222-2222-4222-8222-222222222222"
E1 = "44444444-4444-4444-8444-444444444444"
RESIDUAL_BODY = {"external_ids": [T1], "journal_entry_id": E1, "kind": "bank_fee"}


class TestResidualRoute:
  """residual-route.test.ts."""

  async def test_401_without_a_session(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "POST", RESIDUAL_URL, json=RESIDUAL_BODY)
    assert res.status_code == 401

  async def test_400_on_a_body_without_kind_404_on_a_malformed_key(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    bad = await client.post(RESIDUAL_URL, json={"external_ids": [T1], "journal_entry_id": E1})
    assert bad.status_code == 400
    bad_key = await client.post("/reconciliation/accounts/1930/residual", json=RESIDUAL_BODY)
    assert bad_key.status_code == 404
    assert mocks.residual.calls == []

  async def test_books_and_links_forwarding_dry_run(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(RESIDUAL_URL, json={**RESIDUAL_BODY, "dry_run": True})
    assert res.status_code == 200
    args, kwargs = mocks.residual.calls[0]
    assert args[1:] == (
      tenant.company_id,
      tenant.user_id,
      RESIDUAL_KEY,
      {"external_ids": [T1], "journal_entry_id": E1, "kind": "bank_fee", "entry_date": None, "description": None},
    )
    assert kwargs == {"dry_run": True}
    assert res.json()["data"]["residual_journal_entry_id"] == "res-1"

  async def test_maps_refusals_missing_rows_unknown_account_and_requires_write(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks
  ) -> None:
    mocks.residual.queued.append(ReconciliationResidualError("för stort", "RESIDUAL_TOO_LARGE"))
    refused = await client.post(RESIDUAL_URL, json=RESIDUAL_BODY)
    assert refused.status_code == 400
    assert refused.json()["code"] == "RESIDUAL_TOO_LARGE"
    mocks.residual.queued.append(ReconciliationResidualError("saknas", "RESIDUAL_ROWS_NOT_FOUND"))
    assert (await client.post(RESIDUAL_URL, json=RESIDUAL_BODY)).status_code == 404
    mocks.residual.queued.append(None)
    assert (await client.post(RESIDUAL_URL, json=RESIDUAL_BODY)).status_code == 404
    await make_viewer(session, tenant)
    assert (await client.post(RESIDUAL_URL, json=RESIDUAL_BODY)).status_code == 403


SIGNOFF_ID = "77777777-7777-4777-8777-777777777777"
SIGNOFF_URL = "/reconciliation/accounts/skattekonto/signoff"


class TestSignoffRoutes:
  """signoff-route.test.ts."""

  async def test_401_without_a_session(self, app: FastAPI, tenant: Seeded, mocks: Mocks) -> None:
    res = await anonymous(app, "GET", SIGNOFF_URL)
    assert res.status_code == 401

  async def test_get_lists_the_history_and_passes_include_reopened_and_limit(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.get(f"{SIGNOFF_URL}?include_reopened=1&limit=5")
    assert res.status_code == 200
    assert res.json()["data"]["signoffs"][0]["id"] == SIGNOFF_ID
    args, kwargs = mocks.list_signoffs.calls[0]
    assert args[1:] == (tenant.company_id, "skattekonto")
    assert kwargs == {"limit": 5, "include_reopened": True}

  async def test_get_404s_a_malformed_account_key(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    assert (await client.get("/reconciliation/accounts/1630/signoff")).status_code == 404

  async def test_post_signs_off_with_the_validated_body_and_forwards_dry_run(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(SIGNOFF_URL, json={"through_date": "2026-07-31", "note": "ok", "dry_run": True})
    assert res.status_code == 200
    args, kwargs = mocks.sign.calls[0]
    assert args[1:] == (tenant.company_id, tenant.user_id, "skattekonto", {"through_date": "2026-07-31", "note": "ok", "force": None, "external_balance": None})
    assert kwargs == {"dry_run": True}

  async def test_post_forwards_a_stated_external_balance_and_400s_a_non_numeric_one(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(
      "/reconciliation/accounts/manual:2350/signoff", json={"through_date": "2026-07-31", "external_balance": -250000, "note": "Enligt engagemangsbesked"}
    )
    assert res.status_code == 200
    args, kwargs = mocks.sign.calls[0]
    assert args[3:] == ("manual:2350", {"through_date": "2026-07-31", "note": "Enligt engagemangsbesked", "force": None, "external_balance": -250000})
    assert kwargs == {"dry_run": False}
    bad = await client.post("/reconciliation/accounts/manual:2350/signoff", json={"through_date": "2026-07-31", "external_balance": "250 000"})
    assert bad.status_code == 400

  async def test_post_400s_a_missing_or_malformed_through_date(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(SIGNOFF_URL, json={"through_date": "31/07/2026"})
    assert res.status_code == 400
    assert mocks.sign.calls == []

  async def test_post_maps_refusals_races_and_a_null_result(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    mocks.sign.queued.append(ReconciliationSignoffError("oförklarat", "NOT_RECONCILED", {"unexplained_difference": 53717}))
    refused = await client.post(SIGNOFF_URL, json={"through_date": "2026-07-31"})
    assert refused.status_code == 400
    body = refused.json()
    assert (body["code"], body["error"]) == ("NOT_RECONCILED", "oförklarat")
    # The dialog previews with dry_run and reads the amount from here.
    assert body["details"] == {"unexplained_difference": 53717}

    mocks.sign.queued.append(ReconciliationSignoffError("okänt", "OUTSIDE_UNKNOWN"))
    unknown = await client.post(SIGNOFF_URL, json={"through_date": "2026-07-31"})
    assert "details" not in unknown.json()

    mocks.sign.queued.append(ReconciliationSignoffError("race", "SIGNOFF_RACE"))
    assert (await client.post(SIGNOFF_URL, json={"through_date": "2026-07-31"})).status_code == 409

    mocks.sign.queued.append(None)
    assert (await client.post(SIGNOFF_URL, json={"through_date": "2026-07-31"})).status_code == 404

  async def test_post_requires_write_permission(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, mocks: Mocks) -> None:
    await make_viewer(session, tenant)
    res = await client.post(SIGNOFF_URL, json={"through_date": "2026-07-31"})
    assert res.status_code == 403
    assert mocks.sign.calls == []

  async def test_reopen_stamps_accepts_an_empty_body_and_404s_a_malformed_id(self, client: httpx.AsyncClient, tenant: Seeded, mocks: Mocks) -> None:
    res = await client.post(f"{SIGNOFF_URL}/{SIGNOFF_ID}/reopen")
    assert res.status_code == 200
    args, kwargs = mocks.reopen.calls[0]
    assert args[1:] == (tenant.company_id, tenant.user_id, "skattekonto", SIGNOFF_ID)
    assert kwargs == {"reason": None}
    assert (await client.post(f"{SIGNOFF_URL}/not-a-uuid/reopen")).status_code == 404
    mocks.reopen.queued.append(ReconciliationSignoffError("redan", "ALREADY_REOPENED"))
    assert (await client.post(f"{SIGNOFF_URL}/{SIGNOFF_ID}/reopen", json={"reason": "x"})).status_code == 400
