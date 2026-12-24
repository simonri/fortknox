"""Port of src/app/api/invoices/autogiro/__tests__/routes.test.ts (27). The TS mocked the services; here they run over real
rows, except the report side (api.invoices.autogiro_report) and the bank-row attachment (api.sie.service), stubs patched the
way the TS patched them."""

import base64
import json
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.invoices import autogiro_report
from api.invoices.autogiro_flag import autogiro_rollout, is_autogiro_enabled
from api.models.user import User
from api.settings import settings
from api.sie import service as sie_service
from api.tests.invoicing.conftest import set_role
from api.tests.invoicing.test_autogiro_service import Autogiro
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE = "/invoices/autogiro"
ID = "11111111-1111-4111-8111-111111111111"
AGREEMENT = {"customer_number": "123456", "bankgiro": "991-2346"}


@pytest.fixture(autouse=True)
def rollout(company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "AUTOGIRO_COMPANY_IDS", str(company))


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> Any:
  return lambda: monkeypatch.setattr(settings, "AUTOGIRO_COMPANY_IDS", "")


@pytest_asyncio.fixture
async def ag(session: AsyncSession, company: UUID, user: User) -> Autogiro:
  autogiro = Autogiro(session, company, user)
  await autogiro.seed()
  return autogiro


def code(res: httpx.Response) -> str:
  return str(res.json()["error"]["code"])


class Recorded:
  """An async stand-in answering `answer` and recording its keyword arguments."""

  def __init__(self, answer: Any) -> None:
    self.answer = answer
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args[1:], kwargs))
    return self.answer


@pytest.mark.parametrize(
  ("method", "path"),
  [
    ("GET", ""),
    ("PUT", "/settings"),
    ("GET", f"/mandates?customer_id={ID}"),
    ("POST", "/mandates"),
    ("PATCH", f"/mandates/{ID}"),
    ("POST", f"/mandates/{ID}/cancel"),
    ("POST", "/debit-files"),
    ("POST", f"/debit-files/{ID}/withdraw"),
    ("GET", f"/files/{ID}"),
    ("POST", "/reports"),
    ("POST", "/settle"),
  ],
)
async def test_returns_401_when_unauthenticated(app: FastAPI, company: UUID, method: str, path: str) -> None:
  assert (await anonymous(app, method, BASE + path)).status_code == 401


@pytest.mark.parametrize(
  ("method", "path"),
  [("PUT", "/settings"), ("POST", "/mandates"), ("PATCH", f"/mandates/{ID}"), ("POST", f"/mandates/{ID}/cancel"), ("POST", "/debit-files")]
  + [("POST", f"/debit-files/{ID}/withdraw"), ("POST", "/reports"), ("POST", "/settle")],
)
async def test_refuses_a_viewer_every_write(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, method: str, path: str) -> None:
  """Added in the port: requireWrite."""
  await set_role(session, company, user.id, "viewer")
  assert (await client.request(method, BASE + path)).status_code == 403


class TestOverview:
  async def test_returns_the_overview_and_whether_the_company_may_start(self, client: httpx.AsyncClient, company: UUID, closed: Any) -> None:
    res = await client.get(BASE)
    assert res.status_code == 200
    assert res.json() == {"data": {"enabled": True, "overview": {"settings": None, "mandates": [], "due": [], "debits": [], "files": []}}}
    closed()
    assert (await client.get(BASE)).json()["data"]["enabled"] is False


class TestSettings:
  async def test_is_refused_outside_the_rollout(self, client: httpx.AsyncClient, company: UUID, closed: Any) -> None:
    closed()
    res = await client.put(f"{BASE}/settings", json=AGREEMENT)
    assert (res.status_code, code(res)) == (403, "AUTOGIRO_NOT_ENABLED")
    assert (await client.get(BASE)).json()["data"]["overview"]["settings"] is None

  async def test_validates_the_body_and_maps_the_service_refusal(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.put(f"{BASE}/settings", json={"customer_number": ""})).status_code == 400
    res = await client.put(f"{BASE}/settings", json={**AGREEMENT, "bankgiro": "991-2347"})
    assert (res.status_code, code(res)) == (400, "AUTOGIRO_SETTINGS_INVALID")

  async def test_saves_the_agreement(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.put(f"{BASE}/settings", json=AGREEMENT)
    assert res.status_code == 200
    assert res.json() == {"data": {"settings": {"customer_number": "123456", "bankgiro": "9912346"}}}


class TestMandates:
  async def test_get_wants_a_customer_and_lists_that_customers_mandates(self, client: httpx.AsyncClient, ag: Autogiro) -> None:
    assert (await client.get(f"{BASE}/mandates")).status_code == 400
    data = (await client.get(f"{BASE}/mandates", params={"customer_id": str(ag.customer)})).json()["data"]
    assert (data["enabled"], data["settings_ready"]) == (True, True)
    assert [(m["id"], m["payer_number"], m["status"]) for m in data["mandates"]] == [(await ag.mandate_id(), "5501", "active")]
    assert (await client.get(f"{BASE}/mandates", params={"customer_id": str(uuid4())})).json()["data"]["mandates"] == []

  async def test_post_registers_an_existing_mandate_gated_and_validated_refusals_mapped(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, closed: Any
  ) -> None:
    ag = Autogiro(session, company, user)
    await ag.seed(mandate=False)

    async def post(customer: str, payer: str) -> httpx.Response:
      return await client.post(f"{BASE}/mandates", json={"customer_id": customer, "payer_number": payer})

    assert (await post("nope", "1")).status_code == 400
    assert (await post(str(uuid4()), "1")).status_code == 404
    res = await post(str(ag.customer), "5501")
    assert res.status_code == 201
    assert res.json() == {"data": {"mandate": {**res.json()["data"]["mandate"], "id": await ag.mandate_id(), "payer_number": "5501"}}}
    assert (await post(str(ag.customer), "1")).status_code == 409
    closed()
    assert (await post(str(ag.customer), "1")).status_code == 403

  async def test_patch_validates_maps_a_missing_mandate_to_404_and_links(self, client: httpx.AsyncClient, ag: Autogiro) -> None:
    assert (await client.patch(f"{BASE}/mandates/x", json={"customer_id": None})).status_code == 400
    assert (await client.patch(f"{BASE}/mandates/{ID}", json={"customer_id": "x"})).status_code == 400
    assert (await client.patch(f"{BASE}/mandates/{ID}", json={})).status_code == 400
    assert (await client.patch(f"{BASE}/mandates/{ID}", json={"customer_id": str(ag.customer)})).status_code == 404
    res = await client.patch(f"{BASE}/mandates/{await ag.mandate_id()}", json={"customer_id": None})
    assert (res.status_code, res.json()["data"]["mandate"]["customer_id"]) == (200, None)

  async def test_cancels_outside_the_rollout_too_and_maps_404(self, client: httpx.AsyncClient, ag: Autogiro, closed: Any) -> None:
    """A leaving customer must be able to stop."""
    closed()
    assert (await client.post(f"{BASE}/mandates/x/cancel")).status_code == 400
    assert (await client.post(f"{BASE}/mandates/{ID}/cancel")).status_code == 404
    res = await client.post(f"{BASE}/mandates/{await ag.mandate_id()}/cancel")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["mandate"]["status"], data["file"]["filename"]) == ("cancelled", f"autogiro-makulering-5501-{today_iso_stockholm()}.txt")
    assert [f["created_by"] for f in await ag.files()] == [ag.user.id]


class TestDebitFiles:
  async def test_is_gated_validated_and_maps_nothing_to_debit(self, client: httpx.AsyncClient, ag: Autogiro, closed: Any) -> None:
    for ids in (["x"], [], None):
      assert (await client.post(f"{BASE}/debit-files", json={"invoice_ids": ids})).status_code == 400
    res = await client.post(f"{BASE}/debit-files", json={})
    assert (res.status_code, code(res)) == (400, "AUTOGIRO_NOTHING_TO_DEBIT")
    closed()
    assert (await client.post(f"{BASE}/debit-files", json={})).status_code == 403

  async def test_writes_the_file_for_the_chosen_invoices(self, client: httpx.AsyncClient, ag: Autogiro) -> None:
    invoice = await ag.invoice(total=Decimal(500), remaining_amount=Decimal(500))
    other = await ag.invoice("1002")
    res = await client.post(f"{BASE}/debit-files", json={"invoice_ids": [str(invoice)]})
    assert res.status_code == 201
    [file] = await ag.files()
    filename = f"autogiro-betalningar-{today_iso_stockholm()}.txt"
    assert res.json() == {"data": {"file": {"id": str(file["id"]), "filename": filename}, "debits": 1, "total": 500, "skipped": []}}
    assert file["created_by"] == ag.user.id
    assert [d["invoice_id"] for d in (await client.get(BASE)).json()["data"]["overview"]["due"]] == [str(other)]

  async def test_withdraw_maps_404_and_409_and_withdraws(self, client: httpx.AsyncClient, ag: Autogiro) -> None:
    await ag.invoice()
    file = (await ag.write())["file"]["id"]
    assert (await client.post(f"{BASE}/debit-files/x/withdraw")).status_code == 400
    assert (await client.post(f"{BASE}/debit-files/{ID}/withdraw")).status_code == 404
    await ag.session.execute(text("UPDATE autogiro_debits SET status = 'failed'"))
    assert (await client.post(f"{BASE}/debit-files/{file}/withdraw")).status_code == 409
    await ag.session.execute(text("UPDATE autogiro_debits SET status = 'sent'"))
    assert (await client.post(f"{BASE}/debit-files/{file}/withdraw")).json() == {"data": {"cancelled": 1}}


async def test_download_maps_a_missing_or_unstored_file_and_answers_the_iso_8859_1_bytes(client: httpx.AsyncClient, ag: Autogiro) -> None:
  await ag.invoice()
  file = (await ag.write())["file"]["id"]
  await ag.session.execute(text("UPDATE autogiro_files SET content = E'Å\\r\\n', filename = 'autogiro betalningar-2026-11-20.txt'"))
  assert (await client.get(f"{BASE}/files/x")).status_code == 400
  assert (await client.get(f"{BASE}/files/{ID}")).status_code == 404
  res = await client.get(f"{BASE}/files/{file}")
  assert res.status_code == 200
  assert res.headers["content-type"] == "text/plain; charset=ISO-8859-1"
  assert res.headers["content-disposition"] == 'attachment; filename="autogiro_betalningar-2026-11-20.txt"'
  assert res.headers["cache-control"] == "no-store"
  assert res.content == b"\xc5\r\n"
  await ag.session.execute(text("UPDATE autogiro_files SET content = NULL"))
  assert (await client.get(f"{BASE}/files/{file}")).status_code == 409


OUTCOME: dict[str, Any] = {
  "ok": True,
  "kind": "payment_specification",
  "applied": True,
  "repeat": False,
  "sealed": False,
  "issues": [],
  "debits": [],
  "mandates": [],
  "settlement": [],
  "answer_file": None,
  "file_id": "r1",
}


class TestReports:
  async def upload(self, client: httpx.AsyncClient, *, file: bytes | None = b"01...", **fields: str) -> httpx.Response:
    files = {"file": ("BET_SPEC.txt", file, "text/plain")} if file is not None else {"other": ("x", b"x")}
    return await client.post(f"{BASE}/reports", data=fields, files=files)

  def report(self, monkeypatch: pytest.MonkeyPatch, **over: Any) -> Recorded:
    recorded = Recorded({**OUTCOME, **over})
    monkeypatch.setattr(autogiro_report, "import_autogiro_report", recorded)
    return recorded

  async def test_refuses_without_a_file_with_bad_decisions_and_maps_the_service_refusal(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    res = await self.upload(client, file=None)
    assert (res.status_code, code(res)) == (400, "BANK_FILE_NO_FILE")
    for decisions in ("{bad", json.dumps({"7001": "maybe"}), json.dumps({"x": "approve"}), "[]"):
      assert (await self.upload(client, decisions=decisions)).status_code == 400
    # Added in the port: the size limit.
    assert code(await self.upload(client, file=b"0" * (10 * 1024 * 1024 + 1))) == "BANK_FILE_TOO_LARGE"
    monkeypatch.setattr(autogiro_report, "import_autogiro_report", Recorded({"ok": False, "code": "AUTOGIRO_REPORT_OLD_LAYOUT"}))
    res = await self.upload(client, apply="true")
    assert (res.status_code, code(res)) == (400, "AUTOGIRO_REPORT_OLD_LAYOUT")

  async def test_attaches_the_debited_deposits_to_the_bank_rows_when_applying(
    self, client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    deposit = {"bankgiro": "991-2346", "date": "2026-11-30", "amount": 1500, "payments": []}
    report = self.report(monkeypatch, settlement=[deposit])
    summary = {"deposits": 1, "matched_deposits": 1, "matched_payments": 2, "no_row": 0, "ambiguous": 0, "ready_rows": 1}
    attach = Recorded({**summary, "outcomes": []})
    monkeypatch.setattr(sie_service, "attach_bg_max_deposits", attach)
    res = await self.upload(client, file="01Å".encode("latin-1"), apply="true")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["kind"], data["filename"], data["settlement"], data["answer_file"]) == ("payment_specification", "BET_SPEC.txt", summary, None)
    assert "ok" not in data
    assert attach.calls == [((), {"company_id": company, "user_id": user.id, "deposits": [deposit], "apply": True})]
    assert report.calls[0][1] == {
      "company_id": company,
      "user_id": user.id,
      "content": "01Å",
      "filename": "BET_SPEC.txt",
      "apply": True,
      "today": today_iso_stockholm(),
      "decisions": None,
    }

  async def test_previews_without_attaching_and_returns_an_answer_file_as_base64_bytes(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    attach = Recorded(None)
    monkeypatch.setattr(sie_service, "attach_bg_max_deposits", attach)
    preview = self.report(monkeypatch, applied=False, settlement=[{"amount": 1}])
    assert (await self.upload(client)).json()["data"]["settlement"] is None
    assert (attach.calls, preview.calls[0][1]["apply"]) == ([], False)

    answered = self.report(monkeypatch, kind="internet_bank_mandates", answer_file={"filename": "svar.txt", "content": "ÅÄ\r\n"})
    res = await self.upload(client, apply="true", decisions=json.dumps({"7001": "approve"}))
    assert res.json()["data"]["answer_file"] == {"filename": "svar.txt", "content_base64": base64.b64encode(b"\xc5\xc4\r\n").decode()}
    assert (answered.calls[0][1]["apply"], answered.calls[0][1]["decisions"]) == (True, {"7001": "approve"})


class TestSettle:
  async def test_maps_a_missing_agreement_and_does_nothing_when_no_debit_day_has_come(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(autogiro_report, "deposits_from_own_debits", Recorded({"ok": False, "code": "AUTOGIRO_SETTINGS_MISSING"}))
    assert (await client.post(f"{BASE}/settle")).status_code == 400
    monkeypatch.setattr(autogiro_report, "deposits_from_own_debits", Recorded({"deposits": [], "debit_ids": []}))
    # The attachment is a stub: reaching it would raise.
    assert (await client.post(f"{BASE}/settle")).json()["data"] == {
      "days": 0,
      "matched_days": 0,
      "debited": 0,
      "ready_rows": 0,
      "no_row": 0,
      "ambiguous": 0,
    }

  async def test_marks_a_day_debited_only_when_its_deposit_found_its_bank_row(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    deposits = [{"date": "2026-11-30", "amount": 1500}, {"date": "2026-12-01", "amount": 300}]
    own = Recorded({"deposits": deposits, "debit_ids": [["deb-1", "deb-2"], ["deb-3"]]})
    outcomes = [{"status": "matched"}, {"status": "no_row"}]
    attach = Recorded({"deposits": 2, "matched_deposits": 1, "ready_rows": 1, "no_row": 1, "ambiguous": 0, "outcomes": outcomes})
    mark = Recorded(None)
    monkeypatch.setattr(autogiro_report, "deposits_from_own_debits", own)
    monkeypatch.setattr(sie_service, "attach_bg_max_deposits", attach)
    monkeypatch.setattr(autogiro_report, "mark_debits_debited", mark)
    res = await client.post(f"{BASE}/settle")
    assert res.status_code == 200
    assert res.json()["data"] == {"days": 2, "matched_days": 1, "debited": 2, "ready_rows": 1, "no_row": 1, "ambiguous": 0}
    assert mark.calls == [((company, ["deb-1", "deb-2"], "2026-11-30"), {})]


class TestRollout:
  """Added in the port: flag.ts has no TS test."""

  async def test_reads_a_list_everyone_and_nobody(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AUTOGIRO_COMPANY_IDS", " a , b,a,, ")
    assert autogiro_rollout() == ["a", "b"]
    assert (is_autogiro_enabled("a"), is_autogiro_enabled("A"), is_autogiro_enabled(None)) == (True, False, False)
    monkeypatch.setattr(settings, "AUTOGIRO_COMPANY_IDS", " * ")
    assert (is_autogiro_enabled("x"), is_autogiro_enabled("")) == (True, False)
    monkeypatch.setattr(settings, "AUTOGIRO_COMPANY_IDS", "")
    assert is_autogiro_enabled("x") is False
