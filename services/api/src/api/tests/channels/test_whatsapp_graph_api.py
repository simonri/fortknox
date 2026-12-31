"""Port of src/extensions/general/whatsapp-inbox/__tests__/graph-api.test.ts: the real client against a fake of Meta's Graph API."""

import json
from typing import Any

import httpx
import pytest
from api.common.fetch_with_timeout import FetchTimeoutError
from api.common.zod import js_length
from api.settings import settings
from api.tests.channels.whatsapp_harness import PHONE
from api.tests.import_export.backup_wire import Wire, answer
from api.whatsapp import graph_api
from api.whatsapp.graph_api import (
  MAX_MEDIA_BYTES,
  RECEIVED_REACTION_EMOJI,
  ChoiceOption,
  GraphApiError,
  MediaFound,
  MediaNotFound,
  MediaTooLargeError,
  ReplyBase,
  SendResult,
  download_media,
  get_display_phone_number,
  is_media_gone,
  lookup_media,
  send_list,
  send_reaction,
  send_reply_buttons,
  send_text,
)
from api.whatsapp.messages import Template
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]

GRAPH = "https://graph.facebook.com/v26.0"
QUESTION: dict[str, Any] = {"to": PHONE, "body": "Vilket företag gäller kvittot?", "template": Template.M6_COMPANY_QUESTION}


@pytest.fixture(autouse=True)
def _no_cached_number() -> None:
  graph_api.reset_display_number_cache()


def accepted(wamid: str) -> httpx.Response:
  return answer({"messages": [{"id": wamid}]})


def sent(wire: Wire) -> dict[str, Any]:
  [request] = wire.requests
  assert str(request.url) == f"{GRAPH}/123456/messages"
  assert request.headers["Authorization"] == "Bearer meta-token"
  return json.loads(request.content)


async def outbound_row(session: AsyncSession) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM whatsapp_messages"))).mappings().one())


class TestSendText:
  async def send(self, session: AsyncSession, template: Template = Template.M18_ERROR) -> SendResult:
    return await send_text(session, to=PHONE, body="Hej!", template=template, reply=ReplyBase(sender_phone_hash="hash-1"))

  async def test_sends_and_persists_an_outbound_row_with_the_response_wamid(self, session: AsyncSession, wire: Wire) -> None:
    wire.answers(accepted("wamid.OUT1"))
    assert await self.send(session, Template.M16_FALLBACK) == SendResult(ok=True, wamid="wamid.OUT1")
    row = await outbound_row(session)
    expected = {
      "direction": "outbound",
      "wamid": "wamid.OUT1",
      "delivery_status": "sent",
      "error_message": None,
      "processing_status": "done",
      "raw_payload": {"template": "m16_fallback"},
      "sender_phone_hash": "hash-1",
    }
    assert {column: row[column] for column in expected} == expected
    assert sent(wire)["text"]["body"] == "Hej!"

  async def test_never_raises_on_non_2xx_and_records_a_failed_row(self, session: AsyncSession, wire: Wire) -> None:
    wire.answers(answer({"error": {}}, 500))
    result = await self.send(session)
    assert (result.ok, result.wamid, result.failure) == (False, None, "http_rejected")
    row = await outbound_row(session)
    assert (row["delivery_status"], row["wamid"]) == ("failed", None)
    # The row keeps why the send failed, not just that it failed.
    assert "HTTP 500" in row["error_message"]

  async def test_never_raises_on_a_network_error(self, session: AsyncSession, wire: Wire) -> None:
    wire.answers(httpx.ConnectError("ECONNRESET"))
    result = await self.send(session)
    assert (result.ok, result.failure) == (False, "transport_error")


class TestInteractiveTitlesAreUnique:
  """Meta #131009 "Duplicate button title"."""

  async def test_reply_buttons_get_distinct_titles_when_two_options_share_a_name(self, session: AsyncSession, wire: Wire) -> None:
    wire.answers(accepted("wamid.BTN"))
    buttons = [ChoiceOption("company-live", "Exempelbolaget AB"), ChoiceOption("company-archived", "Exempelbolaget AB")]
    await send_reply_buttons(session, **QUESTION, buttons=buttons, reply=ReplyBase())
    first, second = (button["reply"] for button in sent(wire)["interactive"]["action"]["buttons"])
    assert first["title"] != second["title"]
    assert max(js_length(first["title"]), js_length(second["title"])) <= 20
    assert (first["id"], second["id"]) == ("company-live", "company-archived")

  async def test_list_rows_get_distinct_titles(self, session: AsyncSession, wire: Wire) -> None:
    wire.answers(accepted("wamid.LIST"))
    options = [
      ChoiceOption("c-1", "Bolag A AB"),
      ChoiceOption("c-2", "Exempel Fastighetsförvaltning AB"),
      ChoiceOption("c-3", "Exempel Fastighetsförvaltning Holding AB"),
      ChoiceOption("c-4", "Bolag D AB"),
    ]
    await send_list(session, **QUESTION, button_label="Välj företag", rows=options, reply=ReplyBase())
    [section] = sent(wire)["interactive"]["action"]["sections"]
    titles = [row["title"] for row in section["rows"]]
    assert len({title.lower() for title in titles}) == 4
    assert max(map(js_length, titles)) <= 24
    assert [row["id"] for row in section["rows"]] == ["c-1", "c-2", "c-3", "c-4"]
    assert (titles[0], titles[3]) == ("Bolag A AB", "Bolag D AB")


class TestSendReaction:
  async def test_posts_a_reaction_payload_targeting_the_inbound_wamid(self, wire: Wire) -> None:
    wire.answers(accepted("wamid.REACT"))
    await send_reaction(PHONE, "wamid.IN1")
    payload = sent(wire)
    assert (payload["type"], payload["to"]) == ("reaction", PHONE)
    assert payload["reaction"] == {"message_id": "wamid.IN1", "emoji": RECEIVED_REACTION_EMOJI}
    # The check mark must never silently become another character.
    assert ord(RECEIVED_REACTION_EMOJI) == 0x2705

  @pytest.mark.parametrize("failure", [answer({"error": {}}, 500), httpx.ConnectError("ECONNRESET")], ids=["non-2xx", "network error"])
  async def test_never_raises(self, wire: Wire, failure: Any) -> None:
    wire.answers(failure)
    await send_reaction(PHONE, "wamid.IN1")
    assert len(wire.requests) == 1

  async def test_never_raises_when_the_access_token_is_missing(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
    await send_reaction(PHONE, "wamid.IN1")
    assert wire.requests == []


class TestLookupMedia:
  async def test_returns_the_fresh_url_and_metadata_when_meta_still_serves_the_id(self, wire: Wire) -> None:
    wire.answers(answer({"url": "https://lookaside.example/m1", "mime_type": "image/jpeg", "file_size": 2048}))
    assert await lookup_media("media-1") == MediaFound(url="https://lookaside.example/m1", mime_type="image/jpeg", file_size=2048)
    assert wire.urls() == [f"{GRAPH}/media-1?phone_number_id=123456"]
    assert wire.headers("Authorization") == ["Bearer meta-token"]

  async def test_returns_a_non_2xx_status_as_a_value_so_the_caller_can_tell_gone_from_unwell(self, wire: Wire) -> None:
    wire.answers(answer({}, 400), answer({}, 503))
    assert await lookup_media("media-1") == MediaNotFound(400, "Media lookup failed (400)")
    unwell = await lookup_media("media-1")
    assert isinstance(unwell, MediaNotFound)
    assert not is_media_gone(unwell.status)

  async def test_a_200_without_a_url_is_inconclusive_not_a_gone_file(self, wire: Wire) -> None:
    wire.answers(answer({"mime_type": "image/jpeg"}))
    result = await lookup_media("media-1")
    assert result == MediaNotFound(200, "Media lookup returned no download URL")
    assert not is_media_gone(200)

  async def test_still_raises_on_a_transport_failure_that_says_nothing_about_the_file(self, wire: Wire) -> None:
    wire.answers(FetchTimeoutError("WhatsApp media lookup timed out"))
    with pytest.raises(FetchTimeoutError):
      await lookup_media("media-1")

  @pytest.mark.parametrize(("status", "gone"), [(400, True), (404, True), *((status, False) for status in (401, 403, 429, 500, 502, 503))])
  async def test_only_the_statuses_that_mean_the_file_itself_is_gone(self, status: int, gone: bool) -> None:
    # The others are our credentials or Meta's health: a receipt must never be discarded because of either.
    assert is_media_gone(status) is gone


class TestDownloadMedia:
  async def test_resolves_the_media_id_downloads_with_bearer_auth_and_returns_the_bytes(self, wire: Wire) -> None:
    wire.answers(answer({"url": "https://lookaside.example/m1", "mime_type": "image/jpeg"}), httpx.Response(200, content=bytes([1, 2, 3, 4])))
    media = await download_media("media-1")
    assert (media.mime, media.file_size, media.data) == ("image/jpeg", 4, bytes([1, 2, 3, 4]))
    assert wire.urls()[1] == "https://lookaside.example/m1"
    assert wire.headers("Authorization")[1] == "Bearer meta-token"

  async def test_rejects_a_non_2xx_lookup(self, wire: Wire) -> None:
    wire.answers(answer({}, 404))
    with pytest.raises(GraphApiError) as failed:
      await download_media("media-1")
    assert failed.value.status == 404

  async def test_rejects_a_non_2xx_download(self, wire: Wire) -> None:
    wire.answers(answer({"url": "https://lookaside.example/m1"}), httpx.Response(410, content=b"gone"))
    with pytest.raises(GraphApiError, match="download failed"):
      await download_media("media-1")

  async def test_rejects_when_the_declared_file_size_exceeds_the_cap(self, wire: Wire) -> None:
    wire.answers(answer({"url": "https://x.example/m1", "file_size": MAX_MEDIA_BYTES + 1}))
    with pytest.raises(MediaTooLargeError):
      await download_media("media-1")
    assert len(wire.requests) == 1

  async def test_rejects_via_the_content_length_header_before_reading_the_body(self, wire: Wire) -> None:
    async def unread():
      raise AssertionError("the body was read")
      yield b""

    declared = httpx.Response(200, headers={"content-length": str(MAX_MEDIA_BYTES + 1)}, content=unread())
    wire.answers(answer({"url": "https://x.example/m1"}), declared)
    with pytest.raises(MediaTooLargeError):
      await download_media("media-1")

  async def test_rejects_an_oversized_stream_even_without_a_content_length_header(self, wire: Wire) -> None:
    async def parts():
      for _ in range(2):
        yield bytes(6 * 1024 * 1024)

    wire.answers(answer({"url": "https://x.example/m1"}), httpx.Response(200, content=parts()))
    with pytest.raises(MediaTooLargeError):
      await download_media("media-1")

  async def test_propagates_timeouts(self, wire: Wire) -> None:
    wire.answers(FetchTimeoutError("WhatsApp media lookup timed out"))
    with pytest.raises(FetchTimeoutError):
      await download_media("media-1")

  async def test_raises_when_the_access_token_is_missing(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "WHATSAPP_ACCESS_TOKEN", "")
    with pytest.raises(GraphApiError, match="WHATSAPP_ACCESS_TOKEN"):
      await download_media("media-1")


class TestGetDisplayPhoneNumber:
  async def test_resolves_and_caches_the_display_number_as_digits(self, wire: Wire) -> None:
    wire.answers(answer({"display_phone_number": "+46 10 123 45 67"}))
    assert await get_display_phone_number() == "46101234567"
    assert await get_display_phone_number() == "46101234567"
    assert len(wire.requests) == 1

  async def test_answers_none_on_failure_instead_of_raising(self, wire: Wire) -> None:
    wire.answers(answer({}, 500))
    assert await get_display_phone_number() is None
