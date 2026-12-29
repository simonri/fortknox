# ruff: noqa: E501 (the expected texts are kept whole, as in the TS)
"""Port of src/extensions/general/mail/lib/__tests__/gmail-client.test.ts: reading a message well enough to know whether it
carries an underlag. Asking Gmail for `format=metadata` returns no `payload.parts`, so every message looked attachment-free;
these pin the format and the MIME walk."""

import time
from typing import Any

import httpx
import pytest
from api.mail import gmail_client
from api.mail.gmail_client import (
  GmailAttachment,
  clear_message_cache,
  describe_attachment,
  fetch_attachment_bytes,
  get_mailbox_address,
  get_message_summary,
  search_message_ids,
)
from api.mail.token_crypto import b64url_encode
from api.mail.types import MailCandidate
from api.tests.fixtures.mail_html import MAIL_HTML_FIXTURES
from api.tests.import_export.backup_wire import Wire, answer

pytestmark = pytest.mark.asyncio

HEADERS = [{"name": "Subject", "value": "Faktura-20251070"}, {"name": "From", "value": "info@tic.io"}]

FORWARDED = {
  "id": "m1",
  "payload": {
    "headers": HEADERS,
    "mimeType": "multipart/mixed",
    "parts": [
      {"mimeType": "text/plain", "body": {"size": 12}},
      {
        "mimeType": "message/rfc822",
        "parts": [
          {
            "mimeType": "multipart/mixed",
            "parts": [
              {"mimeType": "text/html", "body": {"size": 900}},
              {"mimeType": "application/pdf", "filename": "faktura.pdf", "body": {"attachmentId": "att-deep", "size": 51200}},
            ],
          }
        ],
      },
    ],
  },
}


@pytest.fixture(autouse=True)
def fresh_cache() -> None:
  # The cache is keyed by message id, and these tests reuse ids.
  clear_message_cache()


async def summary(wire: Wire, message: dict[str, Any], message_id: str = "m1", connection: str = "conn-1") -> MailCandidate:
  wire.always(lambda: answer(message))
  return await get_message_summary("token", message_id, connection, "invoice@example.se")


class TestGetMessageSummary:
  async def test_asks_for_the_full_message_because_metadata_omits_the_parts_tree(self, wire: Wire) -> None:
    await summary(wire, {"id": "m1", "payload": {"headers": HEADERS}})
    assert wire.urls() == ["https://gmail.googleapis.com/gmail/v1/users/me/messages/m1?format=full"]
    assert wire.headers("authorization") == ["Bearer token"]

  async def test_finds_a_pdf_nested_inside_a_forwarded_message(self, wire: Wire) -> None:
    candidate = await summary(wire, FORWARDED)
    assert (candidate["attachmentIds"], candidate["attachmentNames"], candidate["bodyIsReceipt"]) == (["att-deep"], ["faktura.pdf"], False)

  async def test_does_not_mistake_an_inline_logo_for_an_underlag(self, wire: Wire) -> None:
    logo = {"mimeType": "image/png", "filename": "logo.png", "body": {"attachmentId": "logo", "size": 400}}
    candidate = await summary(wire, {"id": "m1", "payload": {"headers": HEADERS, "parts": [logo]}})
    assert (candidate["attachmentIds"], candidate["bodyIsReceipt"]) == ([], True)

  async def test_reports_a_genuinely_attachment_free_mail_as_a_body_receipt(self, wire: Wire) -> None:
    message = {"id": "m1", "internalDate": "1764058440123", "payload": {"headers": HEADERS, "mimeType": "text/html", "body": {"size": 4000}}}
    candidate = await summary(wire, message)
    assert (candidate["bodyIsReceipt"], candidate["subject"], candidate["from"]) == (True, "Faktura-20251070", "info@tic.io")
    assert candidate["receivedAt"] == "2025-11-25T08:14:00.123Z"


class TestMessageReadsAreNotRepeated:
  async def test_fetches_a_given_message_once_per_mailbox(self, wire: Wire) -> None:
    for _ in range(3):
      await summary(wire, {"id": "cache-me", "payload": {"headers": HEADERS}}, "cache-me")
    assert len(wire.requests) == 1

  async def test_keeps_mailboxes_apart(self, wire: Wire) -> None:
    for connection in ("conn-1", "conn-2"):
      await summary(wire, {"id": "shared", "payload": {"headers": HEADERS}}, "shared", connection)
    assert len(wire.requests) == 2

  async def test_drops_the_oldest_past_the_cap(self, wire: Wire, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gmail_client, "SUMMARY_CACHE_MAX", 2)
    for message_id in ("a", "b", "c", "c", "a"):
      await summary(wire, {"id": message_id}, message_id)
    assert [url.split("/")[-1].split("?")[0] for url in wire.urls()] == ["a", "b", "c", "a"]


class TestGetMailboxAddress:
  async def test_reads_the_address_from_the_gmail_profile_endpoint(self, wire: Wire) -> None:
    wire.answers(answer({"emailAddress": "Owner@Example.test", "messagesTotal": 12}))
    assert await get_mailbox_address("token") == "Owner@Example.test"
    assert wire.urls() == ["https://gmail.googleapis.com/gmail/v1/users/me/profile"]

  async def test_returns_none_when_the_profile_carries_no_address(self, wire: Wire) -> None:
    wire.answers(answer({"messagesTotal": 0}))
    assert await get_mailbox_address("token") is None


READ = {
  "an Outlook invoice mail": "Hej, Bifogat finns faktura 2025-0042 f&ouml;r november. Att betala: 12 500,00 kr inkl. moms. F&ouml;rfallodag 2025-12-31. Bankgiro 123-4567, OCR 20250042. Med v&auml;nliga h&auml;lsningar Anna Exempel Exempel Leverant&ouml;r AB",
  "a web shop receipt": "Ditt kvitto fr&aring;n Exempelbutiken Tack f&ouml;r ditt k&ouml;p! Ordernummer: 100-2381 Kontorsstol Ergo & fotst&ouml;d 2&#160;990,00 kr Frakt 49,00 kr Totalt 3&#160;039,00 kr Varav moms 25 %: 607,80 kr",
  "a receipt forwarded from Gmail": "---------- Forwarded message --------- Från: Exempel Hosting &lt;faktura@hosting.example&gt; Date: tis 25 nov. 2025 kl 09:14 Subject: Kvitto för betalning #48213 To: &lt;ekonomi@foretaget.example&gt; Hej! Vi har tagit emot din betalning på 1 249,00 kr för perioden 2025-11-01 till 2025-11-30. Webbhotell Bas: 999,00 kr Domän foretaget.example: 250,00 kr Kortet slutar på 4242. Detta mejl kan inte besvaras.",
  "a page saved from a supplier portal": "Faktura 7781 window.dataLayer = window.dataLayer || []; if (a d) { track('view') } .no-print{display:none} Exempel Leverant&ouml;r AB Faktura 7781 Fakturadatum: 2025-11-03 Förfallodag: 2025-12-03 Konsulttimmar, 10 h 9&#x00A0;500,00 Moms 25 % 2 375,00 Summa att betala: 11 875,00 SEK Bet.villkor 30 dagar netto. Dr&ouml;jsm&aring;lsr&auml;nta enligt r&auml;ntelagen. <!-- generated 2025-11-03T08:00:00Z",
}


def html_message(html: str) -> dict[str, Any]:
  return {"id": "m-html", "payload": {"headers": HEADERS, "mimeType": "text/html", "body": {"data": b64url_encode(html.encode())}}}


class TestTheBodyText:
  @pytest.mark.parametrize(("name", "html"), MAIL_HTML_FIXTURES)
  async def test_reads_a_mail_as_before(self, wire: Wire, name: str, html: str) -> None:
    assert (await summary(wire, html_message(html)))["bodyText"] == READ[name]

  @pytest.mark.parametrize("unit", ["<style", "<"])
  async def test_answers_at_once_for_a_body_of_markup_that_never_ends(self, wire: Wire, unit: str) -> None:
    # The smaller size first, so a slow step fails here instead of hanging the run.
    spent = 0.0
    for kb in (256, 1024):
      clear_message_cache()
      message = html_message(unit * (kb * 1024 // len(unit)))
      started = time.monotonic()
      await summary(wire, message)
      spent += time.monotonic() - started
      assert spent < 2


class TestTheOtherReads:
  """No TS case of their own: the search service's tests (channels.api.02) reach them through a fake."""

  async def test_searches_with_the_query_and_the_cap(self, wire: Wire) -> None:
    wire.answers(answer({"messages": [{"id": "a"}, {"id": "b"}]}), answer({"resultSizeEstimate": 0}))
    assert await search_message_ids("token", '("438,75" OR "circle") -in:chats') == ["a", "b"]
    assert dict(wire.requests[0].url.params) == {"q": '("438,75" OR "circle") -in:chats', "maxResults": "8"}
    assert await search_message_ids("token", "x", 3) == []

  async def test_a_refusal_names_the_status_and_the_start_of_the_answer(self, wire: Wire) -> None:
    wire.answers(httpx.Response(429, text="r" * 300))
    with pytest.raises(RuntimeError) as refused:
      await search_message_ids("token", "x")
    assert str(refused.value) == f"Gmail 429: {'r' * 200}"

  async def test_an_attachments_bytes_and_its_name_from_the_parts_tree(self, wire: Wire) -> None:
    wire.answers(answer({"data": b64url_encode(b"%PDF\xff\xfe"), "size": 6}), answer({"size": 0}))
    assert await fetch_attachment_bytes("token", "m1", "att-deep") == b"%PDF\xff\xfe"
    assert await fetch_attachment_bytes("token", "m1", "att-deep") is None
    wire.answers(answer(FORWARDED), answer(FORWARDED))
    assert await describe_attachment("token", "m1", "att-deep") == GmailAttachment("faktura.pdf", "application/pdf")
    assert await describe_attachment("token", "m1", "other") is None
