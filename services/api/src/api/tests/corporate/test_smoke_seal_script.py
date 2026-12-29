"""scripts/smoke-signing-seal.ts as `api.cli signing smoke-seal`. Accounted had no tests for it."""

import io
from pathlib import Path

import httpx
import pytest
from api.cli.signing import app
from api.settings import settings
from api.signing.pades_seal import HttpTimestampAuthority
from api.tests.corporate.seal_fixture import TEST_SEAL_P12_BASE64, TEST_SEAL_PASSWORD, SealIntegrity, seal_integrity, tsa
from api.tests.corporate.signing_world import one_page_pdf
from asn1crypto import tsp
from click.testing import Result
from pyhanko.pdf_utils.reader import PdfFileReader
from typer.testing import CliRunner

ON = {
  "FORTKNOX_SIGNING_SEAL_P12_BASE64": TEST_SEAL_P12_BASE64,
  "FORTKNOX_SIGNING_SEAL_P12_PASSWORD": TEST_SEAL_PASSWORD,
  "FORTKNOX_SIGNING_SEAL_TSA_URLS": "https://tsa-1.example, https://tsa-2.example",
}
WHOLE = SealIntegrity(covers_whole_file=True, digest_matches=True, sub_filter="ETSI.CAdES.detached")


@pytest.fixture(autouse=True)
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """No seal in the settings, and authorities that answer without a network."""
  for name in ON:
    monkeypatch.setattr(settings, name.removeprefix("FORTKNOX_"), "")
  authority, urls = tsa(), list[str]()

  async def answer(self: HttpTimestampAuthority, req: tsp.TimeStampReq) -> tsp.TimeStampResp:
    urls.append(self.url)
    return await authority.async_request_tsa_response(req)

  monkeypatch.setattr(HttpTimestampAuthority, "async_request_tsa_response", answer)
  return urls


@pytest.fixture
def out(tmp_path: Path) -> Path:
  return tmp_path / "out.pdf"


def configure(monkeypatch: pytest.MonkeyPatch) -> None:
  for name, value in ON.items():
    monkeypatch.setattr(settings, name.removeprefix("FORTKNOX_"), value)


def env_file(tmp_path: Path, values: dict[str, str]) -> Path:
  path = tmp_path / "seal.env"
  path.write_text("".join(f"{name}={value}\n" for name, value in values.items()))
  return path


def run(*args: object, env: dict[str, str | None] | None = None) -> Result:
  return CliRunner().invoke(app, ["smoke-seal", *map(str, args)], env={"ENV_FILE": None, **(env or {})})


class TestSmokeSeal:
  def test_seals_the_sample_with_the_configured_certificate(self, monkeypatch: pytest.MonkeyPatch, out: Path, asked: list[str]) -> None:
    configure(monkeypatch)
    result = run(out)
    assert result.exit_code == 0, result.output
    sealed = out.read_bytes()
    assert seal_integrity(sealed) == WHOLE
    reader = PdfFileReader(io.BytesIO(sealed))
    # The timestamp inside the seal, and the second one over the stored certificates.
    assert [str(s.sig_object["/SubFilter"]) for s in reader.embedded_signatures] == ["/ETSI.CAdES.detached", "/ETSI.RFC3161"]
    assert set(asked) == {"https://tsa-1.example/"}
    files = reader.root["/Names"]["/EmbeddedFiles"]["/Names"]
    assert files[1]["/UF"] == "signeringsbevis.json"
    assert files[1]["/EF"]["/F"].data == b'{"sample":true}'
    assert "Timestamps:  https://tsa-1.example/, https://tsa-2.example/\n" in result.stdout
    assert f" bytes in, {len(sealed)} bytes out.\nWrote {out}. " in result.stdout

  def test_seals_the_pdf_it_is_given(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, out: Path) -> None:
    configure(monkeypatch)
    pdf = one_page_pdf()
    (tmp_path / "in.pdf").write_bytes(pdf)
    result = run(out, tmp_path / "in.pdf")
    assert result.exit_code == 0, result.output
    assert out.read_bytes().startswith(pdf)
    assert seal_integrity(out.read_bytes()) == WHOLE
    assert f"ms: {len(pdf)} bytes in, " in result.stdout

  def test_takes_the_seal_from_a_settings_file(self, tmp_path: Path, out: Path) -> None:
    result = run(out, env={"ENV_FILE": str(env_file(tmp_path, ON))})
    assert result.exit_code == 0, result.output
    assert seal_integrity(out.read_bytes()) == WHOLE

  def test_a_settings_file_missing_a_value_does_not_borrow_it(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, out: Path) -> None:
    configure(monkeypatch)
    password = "FORTKNOX_SIGNING_SEAL_P12_PASSWORD"
    file = env_file(tmp_path, {name: value for name, value in ON.items() if name != password})
    result = run(out, "--env", file, env={password: TEST_SEAL_PASSWORD})
    assert (result.exit_code, result.stderr) == (1, f"The seal is half configured. Missing: {password}\n")
    assert not out.exists()

  def test_an_unreadable_settings_file_stops_the_run(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, out: Path) -> None:
    configure(monkeypatch)
    result = run(out, "--env", tmp_path / "typo.env")
    assert result.exit_code == 1
    assert result.stderr.startswith(f"Cannot read {tmp_path / 'typo.env'}: ")
    assert not out.exists()

  def test_says_that_no_seal_is_configured(self, out: Path) -> None:
    result = run(out)
    assert (result.exit_code, result.stderr) == (1, f"No seal is configured: {', '.join([*ON][:2])} and {[*ON][2]} are all unset.\n")

  def test_a_run_without_an_output_file_is_a_usage_error(self) -> None:
    assert run().exit_code == 2

  def test_a_password_that_does_not_open_the_certificate_is_said_in_one_line(self, tmp_path: Path, out: Path) -> None:
    result = run(out, "--env", env_file(tmp_path, {**ON, "FORTKNOX_SIGNING_SEAL_P12_PASSWORD": "wrong"}))
    assert (result.exit_code, result.stderr) == (1, "ValueError: Could not load key material from PKCS#12 data\n")

  def test_writes_nothing_when_no_authority_answers(self, monkeypatch: pytest.MonkeyPatch, out: Path) -> None:
    async def down(self: HttpTimestampAuthority, req: tsp.TimeStampReq) -> tsp.TimeStampResp:
      raise httpx.ConnectError("no network in tests")

    configure(monkeypatch)
    monkeypatch.setattr(HttpTimestampAuthority, "async_request_tsa_response", down)
    result = run(out)
    assert (result.exit_code, result.stderr) == (1, "ConnectError: no network in tests\n")
    assert "Certificate: " in result.stdout
    assert not out.exists()
