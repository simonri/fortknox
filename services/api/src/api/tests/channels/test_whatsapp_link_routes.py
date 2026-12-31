"""Port of src/extensions/general/whatsapp-inbox/__tests__/link-routes.test.ts: the settings panel's side of the WhatsApp channel, as a
browser reaches it, on Postgres. The other user's link stands for the RLS policies whatsapp_phone_links_select_own and _update_own:
a caller reads and changes their own link only. Also the replies as they reach Meta's API and the outbound row."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.documents.repository import Fetched
from api.models.user import User
from api.settings import settings
from api.tests.channels.conftest import Wire
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, scalar, set_active_company
from api.tests.import_export.backup_wire import answer
from api.whatsapp import graph_api, repository
from api.whatsapp.graph_api import ReplyBase
from api.whatsapp.linking import MAX_CODES_PER_TTL_WINDOW, consume_link_code
from api.whatsapp.messages import Template
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_registered", "whatsapp_settings")]

LINK = "/extensions/ext/whatsapp-inbox/link"


class Panel:
  """The signed-in member of an active company, and someone else with a link of their own."""

  def __init__(self, client: httpx.AsyncClient, session: AsyncSession, user: UUID, company: UUID, other_link: UUID) -> None:
    self.client, self.session, self.user, self.company, self.other_link = client, session, user, company, other_link

  async def link(self, user: UUID | None = None, **over: Any) -> UUID:
    return await insert_link(self.session, user or self.user, **over)

  async def row(self, link: UUID) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM whatsapp_phone_links WHERE id = :id"), {"id": link})).mappings().one())

  async def message(self, link: UUID, direction: str, at: datetime, **over: Any) -> None:
    row = {"direction": direction, "phone_link_id": link, "message_type": "text", "created_at": at, "processing_status": "done", **over}
    await self.session.execute(text(f"INSERT INTO whatsapp_messages ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})"), row)


async def insert_link(session: AsyncSession, user: UUID, **over: Any) -> UUID:
  row = {"id": uuid4(), "user_id": user, "phone_hash": f"hash-{uuid4()}", "phone_enc": "enc", "phone_masked": "+46 70 *** ** 67", **over}
  await session.execute(text(f"INSERT INTO whatsapp_phone_links ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)})"), row)
  return row["id"]


MUTED_AT = datetime(2026, 8, 1, 10, tzinfo=UTC)


@pytest_asyncio.fixture
async def panel(client: httpx.AsyncClient, session: AsyncSession, user: User) -> Panel:
  company = await insert_company(session, user.id)
  await insert_company_member(session, company, user.id, "owner")
  await set_active_company(session, user.id, company)
  other = await insert_link(session, await insert_user(session), muted_at=MUTED_AT)
  return Panel(client, session, user.id, company, other)


async def fail(*_: Any) -> Fetched:
  return Fetched(rows=[], error={"code": "08006", "message": "connection reset"})


class TestUnmute:
  async def test_clears_muted_at_on_the_callers_own_active_link(self, panel: Panel) -> None:
    revoked = await panel.link(muted_at=MUTED_AT, revoked_at=MUTED_AT)
    link = await panel.link(muted_at=MUTED_AT)
    response = await panel.client.post(f"{LINK}/unmute")
    assert (response.status_code, response.json()) == (200, {"data": {"unmuted": True}})
    assert (await panel.row(link))["muted_at"] is None
    for untouched in (revoked, panel.other_link):
      assert (await panel.row(untouched))["muted_at"] == MUTED_AT

  async def test_404s_when_there_is_no_active_link(self, panel: Panel) -> None:
    assert (await panel.client.post(f"{LINK}/unmute")).status_code == 404


class TestGetLink:
  async def test_includes_the_7_day_health_counters_for_the_caller_link_only(self, panel: Panel) -> None:
    link = await panel.link(verified_at=datetime(2026, 8, 1, 9, tzinfo=UTC))
    now = datetime.now(UTC)
    last = now - timedelta(hours=1)
    failed = {"delivery_status": "failed"}
    parked = {"processing_status": "skipped", "error_message": "Rate limited"}
    for on in (link, panel.other_link):
      await panel.message(on, "outbound", now - timedelta(days=2), **failed)
      await panel.message(on, "outbound", now - timedelta(days=3), **failed)
      await panel.message(on, "outbound", now - timedelta(days=8), **failed)
      await panel.message(on, "inbound", now - timedelta(days=1), **parked)
      await panel.message(on, "inbound", now - timedelta(days=9), **parked)
    await panel.message(link, "outbound", last, delivery_status="sent")
    await panel.message(link, "inbound", last)
    await panel.message(panel.other_link, "inbound", now, **parked)

    response = await panel.client.get(LINK)
    assert response.status_code == 200
    data = response.json()["data"]
    assert datetime.fromisoformat(data.pop("lastInboundAt")) == last
    assert data == {
      "linked": True,
      "phoneMasked": "+46 70 *** ** 67",
      "defaultCompanyId": None,
      "muted": False,
      "verifiedAt": "2026-08-01T09:00:00+00:00",
      "lastInboundEvent": "handled",
      "lastReplyFailed": False,
      "health": {"outboundFailed7d": 2, "parkedInbound7d": 1},
    }

  async def test_reports_linked_false(self, panel: Panel) -> None:
    await panel.link(revoked_at=MUTED_AT)
    assert (await panel.client.get(LINK)).json() == {"data": {"linked": False}}


class TestDefaultCompany:
  async def choose(self, panel: Panel, company: Any) -> httpx.Response:
    return await panel.client.post(f"{LINK}/default-company", json={"companyId": company})

  async def test_400s_on_a_malformed_body(self, panel: Panel) -> None:
    assert (await self.choose(panel, "not-a-uuid")).status_code == 400
    assert (await panel.client.post(f"{LINK}/default-company", content="{")).status_code == 400
    assert (await panel.client.post(f"{LINK}/default-company", json={})).status_code == 400

  async def test_saves_a_live_company_of_the_caller(self, panel: Panel) -> None:
    link = await panel.link()
    response = await self.choose(panel, str(panel.company))
    assert (response.status_code, response.json()) == (200, {"data": {"defaultCompanyId": str(panel.company)}})
    assert (await panel.row(link))["default_company_id"] == panel.company
    assert (await panel.row(panel.other_link))["default_company_id"] is None

  @pytest.mark.parametrize("case", ["archived", "not a member"])
  async def test_403s_when_the_company_is_archived_or_the_caller_is_not_a_member(self, panel: Panel, case: str) -> None:
    link = await panel.link()
    company = await insert_company(panel.session, panel.user)
    if case == "archived":
      await insert_company_member(panel.session, company, panel.user, "owner")
      await panel.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})
    assert (await self.choose(panel, str(company))).status_code == 403
    assert (await panel.row(link))["default_company_id"] is None

  async def test_500s_on_a_failed_membership_read_instead_of_reading_it_as_not_a_member(self, panel: Panel, monkeypatch: pytest.MonkeyPatch) -> None:
    link = await panel.link()
    monkeypatch.setattr(repository, "find_live_membership", fail)
    assert (await self.choose(panel, str(panel.company))).status_code == 500
    assert (await panel.row(link))["default_company_id"] is None

  async def test_clears_the_default_without_any_membership_check(self, panel: Panel, monkeypatch: pytest.MonkeyPatch) -> None:
    link = await panel.link(default_company_id=panel.company)
    monkeypatch.setattr(repository, "find_live_membership", fail)
    response = await self.choose(panel, None)
    assert (response.status_code, response.json()) == (200, {"data": {"defaultCompanyId": None}})
    assert (await panel.row(link))["default_company_id"] is None


class TestRevoke:
  async def test_revokes_the_callers_own_link_also_for_a_viewer(self, panel: Panel) -> None:
    await panel.session.execute(text("UPDATE company_members SET role = 'viewer' WHERE user_id = :u"), {"u": panel.user})
    link = await panel.link()
    assert (await panel.client.post(f"{LINK}/revoke")).json() == {"data": {"revoked": True}}
    assert (await panel.row(link))["revoked_at"] is not None
    assert (await panel.row(panel.other_link))["revoked_at"] is None


class TestStart:
  async def test_mints_one_live_code_with_the_link_that_sends_it(self, panel: Panel, whatsapp_settings: pytest.MonkeyPatch) -> None:
    whatsapp_settings.setattr(settings, "WHATSAPP_PUBLIC_NUMBER", "+46 70 000 00 00")
    first, second = [(await panel.client.post(f"{LINK}/start")).json()["data"] for _ in range(2)]
    assert second["waLink"] == f"https://wa.me/46700000000?text={second['code']}"
    left = datetime.fromisoformat(second["expiresAt"]) - datetime.now(UTC)
    assert timedelta(minutes=9) < left <= timedelta(minutes=10)
    # Minting burns the earlier code; the raw code is stored nowhere.
    assert await consume_link_code(panel.session, first["code"]) is None
    assert await consume_link_code(panel.session, second["code"]) == panel.user
    assert await scalar(panel.session, "SELECT count(*) FROM whatsapp_link_codes WHERE code_hash LIKE 'AC-%'") == 0

  async def test_refuses_a_caller_minting_far_too_fast(self, panel: Panel, wire: Wire) -> None:
    graph_api.reset_display_number_cache()
    wire.answers(answer({"display_phone_number": "+46 70 111 11 11"}))
    links = [(await panel.client.post(f"{LINK}/start")).json()["data"]["waLink"] for _ in range(MAX_CODES_PER_TTL_WINDOW)]
    graph_api.reset_display_number_cache()
    # Meta is asked for the number once.
    assert all(link.startswith("https://wa.me/46701111111?text=AC-") for link in links)
    assert len(wire.requests) == 1
    assert (await panel.client.post(f"{LINK}/start")).status_code == 429

  async def test_503s_when_the_channel_is_not_configured(self, panel: Panel, whatsapp_settings: pytest.MonkeyPatch) -> None:
    whatsapp_settings.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
    assert (await panel.client.post(f"{LINK}/start")).status_code == 503


class TestAReplyOnItsWay:
  async def send(self, panel: Panel) -> tuple[graph_api.SendResult, dict[str, Any]]:
    link = await panel.link()
    sent = await graph_api.send_text(panel.session, to="46701234567", body="Hej", template=Template.M13_HELP, reply=ReplyBase(phone_link_id=link))
    return sent, dict((await panel.session.execute(text("SELECT * FROM whatsapp_messages"))).mappings().one())

  async def test_reaches_meta_and_is_kept_as_a_sent_row(self, panel: Panel, wire: Wire) -> None:
    wire.answers(answer({"messages": [{"id": "wamid.OUT"}]}))
    sent, row = await self.send(panel)
    assert (sent.ok, sent.wamid) == (True, "wamid.OUT")
    [request] = wire.requests
    assert (str(request.url), request.headers["authorization"]) == ("https://graph.facebook.com/v26.0/123456/messages", "Bearer meta-token")
    assert json.loads(request.content) == {
      "messaging_product": "whatsapp",
      "recipient_type": "individual",
      "to": "46701234567",
      "type": "text",
      "text": {"body": "Hej"},
    }
    assert (row["direction"], row["wamid"], row["delivery_status"], row["processing_status"]) == ("outbound", "wamid.OUT", "sent", "done")
    assert (row["body_text"], row["raw_payload"], row["error_message"]) == ("Hej", {"template": "m13_help"}, None)

  @pytest.mark.parametrize(
    ("answered", "failure", "detail"),
    [
      (httpx.Response(400, text="re-engagement needed"), "http_rejected", "Send failed (HTTP 400): re-engagement needed"),
      (httpx.ConnectError("connection reset"), "transport_error", "Send errored: connection reset"),
    ],
  )
  async def test_a_refused_one_never_raises_and_says_why(self, panel: Panel, wire: Wire, answered: Any, failure: str, detail: str) -> None:
    wire.answers(answered)
    sent, row = await self.send(panel)
    assert (sent.ok, sent.failure) == (False, failure)
    assert (row["delivery_status"], row["error_message"]) == ("failed", detail)

  async def test_an_oversized_file_is_refused_on_its_declared_and_on_its_real_size(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_api, "MAX_MEDIA_BYTES", 4)
    found = {"url": "https://lookaside.example/m1", "mime_type": "image/jpeg"}
    wire.answers(answer({**found, "file_size": 5}), answer(found), httpx.Response(200, content=b"12345"), answer(found), httpx.Response(200, content=b"1234"))
    for _ in range(2):
      with pytest.raises(graph_api.MediaTooLargeError):
        await graph_api.download_media("m1")
    media = await graph_api.download_media("m1")
    assert (media.data, media.mime, media.file_size) == (b"1234", "image/jpeg", 4)
