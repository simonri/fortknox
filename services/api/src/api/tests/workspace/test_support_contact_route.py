"""Port of src/app/api/support/contact/__tests__/route.test.ts (15): the real route against the migrated database, with
only the mail service replaced."""

from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.mailer import service as mailer
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_company, insert_company_member, set_active_company
from api.workspace.support_attachments import SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES, SUPPORT_MAX_ATTACHMENTS, support_attachment_filename
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/support/contact"
# Also what the file cap answers: getErrorMessage does not read "Du kan bifoga max 5 filer" as Swedish (FOLLOWUPS).
INVALID_BODY = "Några uppgifter stämmer inte. Kontrollera fälten och försök igen."
PNG_BYTES = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D])

type Upload = tuple[str, tuple[str, bytes, str]]


class FakeMail:
  def __init__(self) -> None:
    self.sent: list[SendEmailOptions] = []
    self.configured = True
    self.result = SendEmailResult(success=True)

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.sent.append(options)
    return self.result


@pytest.fixture(autouse=True)
def mail(monkeypatch: pytest.MonkeyPatch) -> FakeMail:
  fake = FakeMail()
  monkeypatch.setattr(mailer, "_email_service", fake)
  monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "support@example.test")
  return fake


@pytest_asyncio.fixture(autouse=True)
async def company(session: AsyncSession, user: User) -> None:
  company_id = await insert_company(session, user.id)
  await insert_company_member(session, company_id, user.id)
  await set_active_company(session, user.id, company_id)


def png(name: str = "skarmbild.png", pad_to: int = 0) -> Upload:
  return upload(name, PNG_BYTES.ljust(pad_to, b"\0"), "image/png")


def upload(name: str, content: bytes, type_: str) -> Upload:
  return ("files", (name, content, type_))


async def post_form(client: httpx.AsyncClient, files: list[Upload], **fields: str) -> httpx.Response:
  return await client.post(URL, data=fields, files=files)


def form_part(disposition: str, content: bytes, type_: str = "") -> bytes:
  return f"--x\r\nContent-Disposition: form-data; {disposition}\r\n{type_}\r\n".encode() + content + b"\r\n"


PNG_PART = form_part('name="files"; filename="a%22b%41.png"', PNG_BYTES, "Content-Type: image/png\r\n")


async def post_raw_form(client: httpx.AsyncClient, body: bytes) -> httpx.Response:
  return await client.post(URL, content=body, headers={"Content-Type": "multipart/form-data; boundary=x"})


class TestSupportContact:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, client: httpx.AsyncClient, mail: FakeMail) -> None:
    app.dependency_overrides[request_user] = lambda: None
    response = await client.post(URL, json={"message": "Hjälp tack"})
    assert response.status_code == 401
    assert mail.sent == []

  async def test_rejects_a_message_shorter_than_5_characters(self, client: httpx.AsyncClient) -> None:
    for message in ("hej", "  hej   "):
      response = await client.post(URL, json={"message": message})
      assert response.status_code == 400
      assert response.json() == {"error": "Meddelandet måste vara minst 5 tecken"}

  async def test_rejects_a_message_longer_than_5000_characters(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    response = await client.post(URL, json={"message": "a" * 5001})
    assert (response.status_code, response.json()) == (400, {"error": "Meddelandet får vara max 5000 tecken"})
    assert (await client.post(URL, json={"message": "a" * 5000})).status_code == 200
    assert len(mail.sent) == 1

  @pytest.mark.parametrize("content_type", ["application/json", "multipart/form-data"])
  async def test_maps_an_invalid_request_body_to_a_swedish_user_facing_error(self, client: httpx.AsyncClient, content_type: str) -> None:
    response = await client.post(URL, content="{", headers={"Content-Type": content_type})
    assert response.status_code == 400
    assert response.json() == {"error": INVALID_BODY}

  async def test_still_accepts_the_json_body_with_no_attachments(self, client: httpx.AsyncClient, user: User, mail: FakeMail) -> None:
    email, user_id = user.email, user.id
    response = await client.post(URL, json={"subject": "Moms", "message": "Jag fastnar på <ruta 05>\noch 10"})
    assert response.status_code == 200
    [sent] = mail.sent
    assert (sent.to, sent.reply_to, sent.attachments) == ("support@example.test", email, [])
    assert sent.text == f"Från: {email}\nUser ID: {user_id}\nÄmne: Moms\n\nJag fastnar på <ruta 05>\noch 10"
    assert "<p>Jag fastnar på &lt;ruta 05&gt;<br />och 10</p>" in sent.html

  async def test_a_message_without_a_subject_gets_the_default_one(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    await client.post(URL, json={"subject": "  ", "message": "Hjälp tack"})
    assert mail.sent[0].subject == "[fortknox support] Supportärende"

  async def test_attaches_an_uploaded_screenshot_to_the_support_mail(self, client: httpx.AsyncClient, user: User, mail: FakeMail) -> None:
    email = user.email
    response = await post_form(client, [png()], subject="Trasig vy", message="Ser ut så här")
    assert response.status_code == 200
    # The reply address goes back to the dialog, which shows it (accounted#55).
    assert response.json() == {"data": {"sent": True, "reply_to": email}}
    [sent] = mail.sent
    assert sent.subject == "[fortknox support] Trasig vy"
    [attachment] = sent.attachments
    assert (attachment.filename, attachment.content_type, attachment.content) == ("skarmbild.png", "image/png", PNG_BYTES)
    # The reader must see that files came along even in a folded mail client.
    assert "Bilagor (1): skarmbild.png" in (sent.text or "")
    assert "<strong>Bilagor (1):</strong> skarmbild.png" in sent.html

  async def test_strips_path_segments_out_of_the_attachment_filename(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    await post_form(client, [png("../../etc/passwd.png")], message="Se bilagan")
    assert mail.sent[0].attachments[0].filename == "passwd.png"

  async def test_forces_an_attachment_extension_that_matches_the_verified_type(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    await post_form(client, [png("update.exe")], message="Se bilagan")
    assert mail.sent[0].attachments[0].filename == "update.png"

  @pytest.mark.parametrize(
    ("files", "error"),
    [
      pytest.param([upload("tom.png", b"", "image/png")], None, id="an empty attachment instead of silently omitting it"),
      pytest.param([png(f"{i}.png") for i in range(SUPPORT_MAX_ATTACHMENTS + 1)], INVALID_BODY, id="more attachments than the cap allows"),
      pytest.param(
        [png("stor.png", SUPPORT_MAX_ATTACHMENT_TOTAL_BYTES + 1)], "Bilagorna får väga max 4 MB tillsammans", id="attachments over the total size budget"
      ),
      pytest.param(
        [upload("run.sh", b"#!/bin/sh", "application/x-sh")],
        "Bifogade filer måste vara bilder (JPG, PNG, WEBP) eller PDF",
        id="an unsupported attachment type",
      ),
      pytest.param([upload("fake.png", b"not a png at all", "image/png")], None, id="content that does not match its declared type"),
      pytest.param(
        [upload("update.exe", (b"MZ".ljust(16, b"\0") + b"%PDF-").ljust(64, b"\0"), "application/pdf")],
        "PDF-filen har ett ogiltigt innehåll",
        id="an executable-shaped PDF polyglot",
      ),
    ],
  )
  async def test_rejects(self, client: httpx.AsyncClient, mail: FakeMail, files: list[Upload], error: str | None) -> None:
    response = await post_form(client, files, message="Se bilagan")
    assert response.status_code == 400
    body: dict[str, Any] = response.json()
    if error is None:
      assert body["error"].startswith("Filinnehållet kunde inte verifieras som image/png.")
    else:
      assert body == {"error": error}
    assert mail.sent == []

  async def test_a_repeated_field_is_its_first_value_and_a_file_there_is_no_text(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    file, text = ("message", ("m.txt", b"En fil, ingen text", "text/plain")), ("message", (None, "Hjälp tack"))
    response = await client.post(URL, files=[file, text])
    assert (response.status_code, response.json()) == (400, {"error": "Meddelandet måste vara minst 5 tecken"})
    assert mail.sent == []
    assert (await client.post(URL, files=[text, file])).status_code == 200
    assert "Hjälp tack" in (mail.sent[0].text or "")

  async def test_a_form_message_over_a_megabyte_gets_the_length_error(self, client: httpx.AsyncClient) -> None:
    response = await client.post(URL, files=[("message", (None, "a" * 1_100_000))])
    assert (response.status_code, response.json()) == (400, {"error": "Meddelandet får vara max 5000 tecken"})

  async def test_a_filename_is_read_back_from_the_browsers_escapes_only(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    response = await post_raw_form(client, form_part('name="message"', b"Se bilagan") + PNG_PART + b"--x--\r\n")
    assert response.status_code == 200
    assert mail.sent[0].attachments[0].filename == support_attachment_filename('a"b%41.png', "image/png")
    assert "%22" not in (mail.sent[0].text or "")

  async def test_a_form_without_its_closing_boundary_is_refused(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    message = form_part('name="message"', b"Se bilagan")
    for body in (b"", message, message + PNG_PART, message + PNG_PART[:-6]):
      response = await post_raw_form(client, body)
      assert (response.status_code, response.json()) == (400, {"error": INVALID_BODY})
    assert mail.sent == []

  async def test_an_invalid_utf8_byte_in_a_form_field_becomes_the_replacement_character(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    response = await post_raw_form(client, form_part('name="message"', b"Hj\xe4lp tack") + b"--x--\r\n")
    assert response.status_code == 200
    assert "Hj\ufffdlp tack" in (mail.sent[0].text or "")

  async def test_a_form_may_have_more_than_a_thousand_fields(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    body = form_part('name="message"', b"Se bilagan") + form_part('name="other"', b"") * 1001 + b"--x--\r\n"
    assert (await post_raw_form(client, body)).status_code == 200
    assert len(mail.sent) == 1

  async def test_an_invalid_utf8_byte_in_the_json_body_becomes_the_replacement_character(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    response = await client.post(URL, content=b'{"message": "Hj\xe4lp tack"}', headers={"Content-Type": "application/json"})
    assert response.status_code == 200
    assert "Hj\ufffdlp tack" in (mail.sent[0].text or "")

  async def test_returns_503_when_the_email_service_is_not_configured(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    mail.configured = False
    response = await client.post(URL, json={"message": "Hjälp tack"})
    assert (response.status_code, response.json()) == (503, {"error": "E-posttjänsten är inte konfigurerad just nu. Försök igen senare."})

  async def test_returns_500_when_the_send_fails(self, client: httpx.AsyncClient, mail: FakeMail) -> None:
    mail.result = SendEmailResult(success=False, error="boom")
    response = await client.post(URL, json={"message": "Hjälp tack"})
    assert (response.status_code, response.json()) == (500, {"error": "Kunde inte skicka meddelandet. Försök igen."})
