"""scripts/skv-cert-to-env.sh and scripts/smoke-skv-ombud.ts as `api.cli skatteverket` commands. Accounted had no tests for them."""

import base64
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import typer
from api.cli.skatteverket import CERT_NAME, KEY_NAME, app, load_smoke_settings, run_smoke
from api.settings import settings
from api.skatteverket.system_auth import token_provider
from api.skatteverket.system_auth.config import get_system_cert_info, get_system_key_pem
from api.tests.skatteverket.token_endpoint import Identity, issue_identity
from api.tests.skatteverket.world import World, answer
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, load_pem_private_key, pkcs12
from typer.testing import CliRunner

PIN = "1234"
ORG = "165560000000"
LINK = "https://sso.skatteverket.se/ombud?x=1"
ROLES = [{"roll": "skol", "rollbeskrivning": "Skattekonto, bara läsbehörighet"}, {"roll": "momsdeklaration_ombud"}, {"roll": "X1"}]
GRANT = {"huvudman": ORG, "roll": "skol", "rollbeskrivning": "Skattekonto", "giltigFrom": "2026-01-01"}


@pytest.fixture(scope="module")
def identity() -> Identity:
  return issue_identity()


def write_p12(path: Path, identity: Identity, *, with_key: bool = True) -> Path:
  cert, ca = x509.load_pem_x509_certificate(identity.cert_pem.encode()), x509.load_pem_x509_certificate(identity.ca_pem.encode())
  key = load_pem_private_key(identity.key_pem.encode(), None)
  assert isinstance(key, ec.EllipticCurvePrivateKey)
  data = pkcs12.serialize_key_and_certificates(
    b"skv", key if with_key else None, cert if with_key else None, [ca] if with_key else [cert, ca], BestAvailableEncryption(PIN.encode())
  )
  path.write_bytes(data)
  return path


@pytest.fixture
def p12(tmp_path: Path, identity: Identity) -> Path:
  return write_p12(tmp_path / "org.p12", identity)


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
  """The only programs the command finds: each logs its arguments and what it was piped."""
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir()
  monkeypatch.setenv("PATH", str(bin_dir))
  monkeypatch.setenv("SKV_P12_PIN", PIN)
  monkeypatch.delenv("INFISICAL_PROJECT_ID", raising=False)
  monkeypatch.chdir(tmp_path)
  return bin_dir


def fake_tool(bin_dir: Path, name: str, body: str = "") -> Path:
  log = bin_dir / f"{name}.log"
  tool = bin_dir / name
  tool.write_text(f'#!/bin/sh\n{{ echo "$@"; /bin/cat; echo; }} >>"{log}"\n{body}\n')
  tool.chmod(0o755)
  return log


def assert_is_the_identity(values: dict[str, str], identity: Identity) -> None:
  certificates = x509.load_pem_x509_certificates(base64.b64decode(values[CERT_NAME]))
  assert certificates == x509.load_pem_x509_certificates((identity.cert_pem + identity.ca_pem).encode())
  assert base64.b64decode(values[KEY_NAME]).decode() == identity.key_pem


class TestCertToEnv:
  def test_info_prints_the_certificate_and_no_secrets(self, p12: Path, tools: Path) -> None:
    result = CliRunner().invoke(app, ["cert-to-env", str(p12), "info"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[:2] == ["subject=CN=Fortknox test", "issuer=CN=Test CA"]
    assert [line.split("=")[0] for line in lines[2:]] == ["serial", "notBefore", "notAfter"]

  def test_infisical_gets_each_value_on_stdin_never_in_the_arguments(self, p12: Path, tools: Path, identity: Identity, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFISICAL_PROJECT_ID", "proj-1")
    log = fake_tool(tools, "infisical", 'echo "leaked table"')
    result = CliRunner().invoke(app, ["cert-to-env", str(p12), "infisical", "staging"])
    assert result.exit_code == 0, result.output
    cert_args, cert, key_args, key = log.read_text().splitlines()
    assert cert_args == f"secrets set {CERT_NAME}=@/dev/stdin --env=staging --path=/ --projectId=proj-1"
    assert key_args == f"secrets set {KEY_NAME}=@/dev/stdin --env=staging --path=/ --projectId=proj-1"
    assert_is_the_identity({CERT_NAME: cert, KEY_NAME: key}, identity)
    assert key not in result.output

  def test_infisical_failing_stops_before_the_next_value(self, p12: Path, tools: Path) -> None:
    log = fake_tool(tools, "infisical", "exit 3")
    result = CliRunner().invoke(app, ["cert-to-env", str(p12), "infisical"])
    assert result.exit_code == 1
    assert "infisical login" in result.output
    assert len(log.read_text().splitlines()) == 2

  def test_the_clipboard_holds_one_value_at_a_time_and_ends_empty(self, p12: Path, tools: Path, identity: Identity) -> None:
    log = fake_tool(tools, "wl-copy")
    result = CliRunner().invoke(app, ["cert-to-env", str(p12), "clipboard"], input="\n\n")
    assert result.exit_code == 0, result.output
    copied = log.read_text().splitlines()
    assert_is_the_identity({CERT_NAME: copied[1], KEY_NAME: copied[3]}, identity)
    assert copied[4:] == ["--clear", ""]

  def test_env_local_replaces_both_values_in_an_owner_only_file_the_settings_read(
    self, p12: Path, tools: Path, identity: Identity, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    env = Path(".env")
    env.write_text(f"FORTKNOX_APP_NAME=kept\n{KEY_NAME}=old\n")
    env.chmod(0o644)
    result = CliRunner().invoke(app, ["cert-to-env", str(p12), "env-local"], input="test\n")
    assert result.exit_code == 0, result.output
    lines = env.read_text().splitlines()
    assert lines[0] == "FORTKNOX_APP_NAME=kept"
    assert_is_the_identity(dict(line.split("=", 1) for line in lines[1:]), identity)
    assert len(lines) == 3
    assert env.stat().st_mode & 0o777 == 0o600

    loaded = load_smoke_settings(env)
    for name in ("SKATTEVERKET_SYSTEM_CERT_PEM_B64", "SKATTEVERKET_SYSTEM_KEY_PEM_B64"):
      monkeypatch.setattr(settings, name, getattr(loaded, name))
    info = get_system_cert_info()
    assert info is not None
    assert info.subject == "CN=Fortknox test"
    assert get_system_key_pem() == identity.key_pem

  def test_env_local_writes_nothing_without_the_typed_confirmation(self, p12: Path, tools: Path) -> None:
    result = CliRunner().invoke(app, ["cert-to-env", str(p12), "env-local"], input="yes\n")
    assert result.exit_code == 1
    assert not Path(".env").exists()

  def test_a_file_without_a_private_key_writes_nothing(self, tmp_path: Path, tools: Path, identity: Identity) -> None:
    keyless = write_p12(tmp_path / "keyless.p12", identity, with_key=False)
    log = fake_tool(tools, "infisical")
    result = CliRunner().invoke(app, ["cert-to-env", str(keyless), "infisical"])
    assert result.exit_code == 1
    assert f"No usable {KEY_NAME}" in result.output
    assert not log.exists()

  def test_the_pin_comes_from_the_keyring_then_from_a_hidden_prompt(self, p12: Path, tools: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SKV_P12_PIN")
    prompted = CliRunner().invoke(app, ["cert-to-env", str(p12), "info"], input=f"{PIN}\n")
    assert prompted.exit_code == 0, prompted.output
    assert PIN not in prompted.output

    monkeypatch.setenv("SKV_SECRET_TOOL_ATTRS", "service skv")
    log = fake_tool(tools, "secret-tool", f"echo {PIN}")
    kept = CliRunner().invoke(app, ["cert-to-env", str(p12), "info"])
    assert kept.exit_code == 0, kept.output
    assert log.read_text().splitlines()[0] == "lookup service skv"

  def test_refusals(self, p12: Path, tools: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*args: str) -> tuple[int, str]:
      result = CliRunner().invoke(app, ["cert-to-env", *args])
      return result.exit_code, result.output

    assert refused("nope.p12", "info") == (1, "No such file: nope.p12\n")
    assert refused(str(p12), "infisical", "dev") == (1, "Infisical environment must be prod or staging.\n")
    assert refused(str(p12), "vercel")[0] == 2
    monkeypatch.setenv("SKV_P12_PIN", "wrong")
    assert refused(str(p12), "info") == (1, f"Could not open {p12}: wrong PIN, or not a PKCS#12 file.\n")


class TestSmokeSettings:
  def test_the_file_is_the_only_source_of_skatteverket_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORTKNOX_SKATTEVERKET_SYSTEM_CLIENT_ID", "inherited")
    monkeypatch.setenv("FORTKNOX_SKATTEVERKET_API_BASE_URL", "https://inherited.example")
    monkeypatch.setenv("FORTKNOX_POSTGRES_USER", "inherited")
    monkeypatch.setenv("FORTKNOX_POSTGRES_HOST", "inherited")
    env = tmp_path / "skv.env"
    env.write_text("FORTKNOX_SKATTEVERKET_API_BASE_URL=https://file.example\nFORTKNOX_POSTGRES_USER=file\n")
    loaded = load_smoke_settings(env)
    assert (loaded.SKATTEVERKET_SYSTEM_CLIENT_ID, loaded.SKATTEVERKET_API_BASE_URL) == ("", "https://file.example")
    assert (loaded.POSTGRES_USER, loaded.POSTGRES_HOST) == ("file", "inherited")


@pytest.fixture
def smoke(world: World) -> Iterator[World]:
  world.system_auth("off")
  world.configure(
    SKATTEVERKET_API_BASE_URL="https://api.test.skatteverket.se/momsdeklaration/v1",
    SKATTEVERKET_OMBUD_API_BASE_URL="",
    SKATTEVERKET_SKATTEKONTO_API_BASE_URL="",
    SKATTEVERKET_OMBUD_ROLL_LASOMBUD="",
    SKATTEVERKET_OMBUD_ROLL_MOMS="",
    SKATTEVERKET_DISABLED="",
    CONNECTOR_KEY="",
  )
  world.skv.on("/roller", answer(ROLES))
  world.skv.on("/ombud/autentisieratOmbud", answer([GRANT, {**GRANT, "roll": "X1", "rollbeskrivning": None, "giltigTom": "2026-12-31"}]))
  token_provider.reset_system_token_cache_for_tests()
  yield world
  token_provider.reset_system_token_cache_for_tests()


async def run(world: World, **options: Any) -> None:
  await run_smoke(world.session, **{"env_file": "skv.env", "huvudman": None, "djuplank": None, "company": None, **options})


@pytest.mark.asyncio
class TestSmokeOmbud:
  async def test_the_register_steps_run_in_shadow_mode_without_an_audit_row(self, smoke: World, capsys: pytest.CaptureFixture[str]) -> None:
    company_id = await smoke.company(ORG[2:])
    await run(smoke)
    out = capsys.readouterr().out
    assert settings.SKATTEVERKET_SYSTEM_AUTH_MODE == "shadow"
    assert "stub-system-token" not in out
    assert "\n1. Token minted (17 characters, not printed).\n\n2. 3 roles:\n" in out
    assert "  skol         Skattekonto, bara läsbehörighet   <- lasombud\n  momsdeklaration_ombud    <- moms_ombud\n  X1           \n" in out
    assert "  lasombud = skol (default)\n  moms_ombud = momsdeklaration_ombud (default)\n" in out
    assert f"\n3. 2 grants to this ombud:\n  {ORG}  skol Skattekonto  giltigFrom 2026-01-01  giltigTom tillsvidare\n" in out
    assert f"  {ORG}  X1   giltigFrom 2026-01-01  giltigTom 2026-12-31\n" in out
    assert out.endswith("\nAll requested steps passed.\n")
    assert len(smoke.skv.calls) == 2
    assert await smoke.audit(company_id) == []

  async def test_the_company_steps_audit_against_the_company_with_no_user(self, smoke: World, capsys: pytest.CaptureFixture[str]) -> None:
    company_id = await smoke.company(ORG[2:])
    smoke.skv.on("/saldo", answer({"saldoSkatteverket": 1, "saldoKronofogden": 0}))
    smoke.skv.on("/transaktioner", answer({"tidigareTransaktioner": []}))
    smoke.skv.on("/djuplank/utseombud", answer({"djuplank": LINK}))
    await run(smoke, huvudman="556000-0000", djuplank=ORG, company=company_id)
    out = capsys.readouterr().out
    assert f"\n4. Skattekonto {ORG}: saldo fields saldoSkatteverket, saldoKronofogden\n" in out
    assert re.search(rf"\n5\. Deep link \(valid until \d{{4}}-\d\d-\d\d\), roles skol, momsdeklaration_ombud:\n   {re.escape(LINK)}\n", out)
    rows = await smoke.audit(company_id)
    assert len(rows) == 3
    assert {(row["user_id"], row["ag_registered_id"], row["outcome"], row["auth_mode"]) for row in rows} == {(None, ORG, "ok", "system")}

  async def test_a_role_code_missing_from_the_register_fails_step_two(self, smoke: World, capsys: pytest.CaptureFixture[str]) -> None:
    smoke.configure(SKATTEVERKET_OMBUD_ROLL_MOMS="wrong")
    with pytest.raises(typer.Exit) as stopped:
      await run(smoke)
    assert stopped.value.exit_code == 1
    captured = capsys.readouterr()
    assert "  moms_ombud = wrong (FORTKNOX_SKATTEVERKET_OMBUD_ROLL_MOMS): NOT in /roller\n" in captured.out
    assert "No role wrong in the register: set the right code in FORTKNOX_SKATTEVERKET_OMBUD_ROLL_MOMS." in captured.err
    assert not smoke.skv.to("autentisieratOmbud")

  async def test_stops_with_skatteverkets_answer(self, smoke: World, capsys: pytest.CaptureFixture[str]) -> None:
    smoke.skv.on("/roller", answer("boom", 500))
    with pytest.raises(typer.Exit):
      await run(smoke)
    err = capsys.readouterr().err
    assert "FAILED at 2. GET /roller\n  OmbudApiError OBR_HTTP_ERROR: Ombudshantering svarade 500 (roller): boom" in err

  @pytest.mark.parametrize(
    ("options", "message"),
    [({"huvudman": ORG}, "Steps 4 and 5 need --company <uuid>"), ({"djuplank": "12"}, "Not an org number: 12")],
  )
  async def test_a_company_step_needs_a_company_and_an_org_number(
    self, smoke: World, capsys: pytest.CaptureFixture[str], options: dict[str, str], message: str
  ) -> None:
    with pytest.raises(typer.Exit):
      await run(smoke, **options)
    assert message in capsys.readouterr().err
    assert len(smoke.skv.calls) == 2

  async def test_nothing_is_called_when_system_auth_is_not_configured(self, smoke: World, capsys: pytest.CaptureFixture[str]) -> None:
    smoke.configure(SKATTEVERKET_SYSTEM_AUTH_MECHANISM="mtls", SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL="")
    with pytest.raises(typer.Exit):
      await run(smoke)
    captured = capsys.readouterr()
    assert "  token endpoint   (FORTKNOX_SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL missing)\n" in captured.out
    assert "System auth is not configured" in captured.err
    assert smoke.skv.calls == []


class TestSmokeCommand:
  def test_an_unreadable_settings_file_stops_the_run(self, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["smoke-ombud"], env={"ENV_FILE": str(tmp_path / "typo.env")})
    assert result.exit_code == 1
    assert "Cannot read" in result.output

  def test_runs_from_a_cold_start_on_the_file_alone(self, tmp_path: Path) -> None:
    env = tmp_path / "skv.env"
    env.write_text("")
    inherited = {**os.environ, "FORTKNOX_SKATTEVERKET_SYSTEM_CLIENT_ID": "inherited"}
    done = subprocess.run(
      [sys.executable, "-m", "api.cli", "skatteverket", "smoke-ombud", "--env", str(env)], capture_output=True, text=True, check=False, env=inherited
    )
    assert done.returncode == 1
    assert "(FORTKNOX_SKATTEVERKET_SYSTEM_CLIENT_ID missing)" in done.stdout
    assert done.stderr.strip() == "System auth is not configured: token URL, certificate and key are required."
