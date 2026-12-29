"""POST /import/bank-file/deposit-specification (port of src/app/api/import/bank-file/deposit-specification/__tests__/
route.test.ts, 10 cases). The files are Accounted's own fixtures (bgmax-fixture.ts, camt054-fixture.ts), written out. The
cases that read one wait for the parsers (import_export.api.19) and fake the attaching, as the TS did; until then
TestTheRoute runs the same route over a faked reading."""

from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.sie.bgmax import attach
from api.sie.bgmax import parser as bgmax
from api.sie.camt054 import parser as camt054
from api.tests.import_export.arcim import Fake, Fakes
from api.tests.parties.conftest import anonymous, as_viewer
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/import/bank-file/deposit-specification"
FILES = Path(__file__).parent / "fixtures/deposit_specification"
STATEMENT = '<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt></BkToCstmrStmt></Document>'
needs_bgmax = pytest.mark.needs_stub("api.sie.bgmax.parser.parse_bg_max")
needs_camt054 = pytest.mark.needs_stub("api.sie.camt054.parser.parse_camt054")


def summary(applied: bool) -> dict[str, Any]:
  return {
    "applied": applied,
    "deposits": 4,
    "payments": 6,
    "matched_deposits": 3,
    "matched_payments": 5,
    "suggested_payments": 4 if applied else 0,
    "ready_rows": 2 if applied else 0,
    "booked_rows": 0,
    "no_row": 1,
    "ambiguous": 0,
    "outcomes": [],
  }


@pytest.fixture
def attaching(monkeypatch: pytest.MonkeyPatch) -> Fake:
  return Fakes(monkeypatch).patch(attach, "attach_bg_max_deposits", lambda **options: summary(options["apply"]))


async def upload(client: httpx.AsyncClient, content: str | bytes | None, *, apply: bool | None = None) -> httpx.Response:
  data = {"apply": str(apply).lower()} if apply is not None else {"x": "y"}
  data_bytes = content.encode() if isinstance(content, str) else content
  return await client.post(URL, data=data, files={"file": ("BGMAX_20260930.txt", data_bytes, "text/plain")} if data_bytes is not None else {})


def fixture(name: str) -> bytes:
  return (FILES / name).read_bytes()


def code(response: httpx.Response) -> tuple[int, str]:
  return response.status_code, response.json()["error"]["code"]


async def test_answers_401_when_unauthenticated(app: FastAPI, company: UUID, attaching: Fake) -> None:
  assert (await anonymous(app, "POST", URL, files={"file": ("BGMAX.txt", fixture("bgmax_september.txt"))})).status_code == 401
  assert attaching.calls == []


async def test_refuses_a_request_without_a_file(client: httpx.AsyncClient, company: UUID) -> None:
  assert code(await upload(client, None)) == (400, "BANK_FILE_NO_FILE")


async def test_is_closed_to_a_viewer(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, attaching: Fake) -> None:
  await as_viewer(session, company, user)
  assert (await upload(client, fixture("bgmax_september.txt"), apply=True)).status_code == 403
  assert attaching.calls == []


@needs_camt054
async def test_refuses_a_file_that_is_neither_a_bg_max_file_nor_a_camt054_notification(client: httpx.AsyncClient, company: UUID, attaching: Fake) -> None:
  for content in ("Bokföringsdag;Text;Belopp\n2026-09-14;BG 123-4567;1500,00", STATEMENT):
    assert code(await upload(client, content)) == (400, "BGMAX_NOT_DEPOSIT_FILE")
  assert attaching.calls == []


@needs_bgmax
async def test_refuses_a_bankgirot_test_file(client: httpx.AsyncClient, company: UUID, attaching: Fake) -> None:
  assert code(await upload(client, fixture("bgmax_test_file.txt"), apply=True)) == (400, "BGMAX_TEST_FILE")
  assert attaching.calls == []


@needs_bgmax
async def test_refuses_a_file_whose_deposits_do_not_add_up(client: httpx.AsyncClient, company: UUID) -> None:
  assert code(await upload(client, fixture("bgmax_does_not_add_up.txt"), apply=True)) == (400, "BGMAX_NO_DEPOSITS")


@needs_bgmax
async def test_previews_by_default_matching_the_deposits_without_writing(client: httpx.AsyncClient, company: UUID, user: User, attaching: Fake) -> None:
  response = await upload(client, fixture("bgmax_september.txt"))
  assert response.status_code == 200
  [(_, options)] = attaching.calls
  assert (options["company_id"], options["user_id"], options["apply"], len(options["deposits"])) == (company, user.id, False, 4)
  data = response.json()["data"]
  assert (data["applied"], data["date_from"], data["date_to"], data["matched_deposits"], data["no_row"]) == (False, "2026-09-14", "2026-09-30", 3, 1)


@needs_bgmax
async def test_attaches_when_asked_to_apply(client: httpx.AsyncClient, company: UUID, attaching: Fake) -> None:
  response = await upload(client, fixture("bgmax_september.txt"), apply=True)
  assert response.status_code == 200
  assert attaching.calls[0][1]["apply"] is True
  data = response.json()["data"]
  assert (data["applied"], data["matched_payments"], data["ready_rows"], data["filename"]) == (True, 5, 2, "BGMAX_20260930.txt")


@needs_camt054
async def test_reads_a_camt054_notification_and_hands_its_entries_over_as_deposits(client: httpx.AsyncClient, company: UUID, attaching: Fake) -> None:
  response = await upload(client, fixture("camt054_december.xml"), apply=True)
  assert response.status_code == 200
  [(_, options)] = attaching.calls
  assert (options["apply"], options["source"]) == (True, "camt054")
  [deposit] = options["deposits"]
  assert (deposit["date"], deposit["amount"], len(deposit["payments"])) == ("2026-12-01", 1500, 3)
  assert isinstance(deposit["account"]["iban"], str)
  data = response.json()["data"]
  assert (data["applied"], data["date_from"], data["date_to"], data["rejected_deposits"]) == (True, "2026-12-01", "2026-12-01", 0)


@needs_camt054
async def test_refuses_a_camt054_notification_with_nothing_to_attach(client: httpx.AsyncClient, company: UUID, attaching: Fake) -> None:
  assert code(await upload(client, fixture("camt054_debits_only.xml"), apply=True)) == (400, "CAMT054_NO_DEPOSITS")
  assert attaching.calls == []


class Reading:
  """What the two parsers say of the uploaded file."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.format: str | None = "bgmax"
    self.content: list[str] = []
    self.parsed: dict[str, Any] = {
      "deposits": [{"date": "2026-09-14"}],
      "rejected_deposits": 1,
      "test_file": False,
      "date_from": "2026-09-14",
      "date_to": "2026-09-30",
      "issues": [{"line": 7, "severity": "warning", "message": f"Rad {line}"} for line in range(7)],
    }
    monkeypatch.setattr(bgmax, "detect_bg_max", lambda _content: self.format == "bgmax")
    monkeypatch.setattr(camt054, "detect_camt054", lambda _content: self.format == "camt054")
    monkeypatch.setattr(bgmax, "parse_bg_max", self.parse)
    monkeypatch.setattr(camt054, "parse_camt054", lambda content: {k: v for k, v in self.parse(content).items() if k != "test_file"})

  def parse(self, content: str) -> dict[str, Any]:
    self.content.append(content)
    return self.parsed


@pytest.fixture
def reading(monkeypatch: pytest.MonkeyPatch) -> Reading:
  return Reading(monkeypatch)


class TestTheRoute:
  @pytest.mark.parametrize("file_format", ["bgmax", "camt054"])
  @pytest.mark.parametrize("apply", [None, False, True])
  async def test_attaches_only_when_asked_to_apply(
    self, client: httpx.AsyncClient, company: UUID, user: User, attaching: Fake, reading: Reading, file_format: str, apply: bool | None
  ) -> None:
    reading.format = file_format
    # Windows-1252, as banks write it: the route decodes the file.
    response = await upload(client, "Räksmörgås".encode("cp1252"), apply=apply)
    assert response.status_code == 200
    assert reading.content == ["Räksmörgås"]
    [(args, options)] = attaching.calls
    assert args == ()
    assert options == {
      "company_id": company,
      "user_id": user.id,
      "deposits": [{"date": "2026-09-14"}],
      "apply": apply is True,
      "source": file_format,
    }
    assert response.json()["data"] == {
      "filename": "BGMAX_20260930.txt",
      "format": file_format,
      "date_from": "2026-09-14",
      "date_to": "2026-09-30",
      "rejected_deposits": 1,
      "issues": [{"severity": "warning", "message": f"Rad {line}"} for line in range(7)],
      **summary(apply is True),
    }

  async def test_names_what_the_file_is_not(self, client: httpx.AsyncClient, company: UUID, attaching: Fake, reading: Reading) -> None:
    reading.format = None
    assert code(await upload(client, "x")) == (400, "BGMAX_NOT_DEPOSIT_FILE")
    reading.format = "bgmax"
    reading.parsed["test_file"] = True
    assert code(await upload(client, "x")) == (400, "BGMAX_TEST_FILE")
    reading.parsed |= {"test_file": False, "deposits": []}
    empty = await upload(client, "x")
    assert code(empty) == (400, "BGMAX_NO_DEPOSITS")
    assert empty.json()["error"]["details"] == {"issues": [f"Rad {line}" for line in range(5)]}
    reading.format = "camt054"
    assert code(await upload(client, "x")) == (400, "CAMT054_NO_DEPOSITS")
    assert attaching.calls == []

  async def test_refuses_a_file_over_10_mb(self, client: httpx.AsyncClient, company: UUID, reading: Reading) -> None:
    response = await upload(client, b"x" * (10 * 1024 * 1024 + 1))
    assert code(response) == (400, "BANK_FILE_TOO_LARGE")
    assert response.json()["error"]["details"] == {"sizeMb": 10}
    assert reading.content == []
