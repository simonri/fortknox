"""skatteverket's scripts (skatteverket.script.01): scripts/skv-cert-to-env.sh and scripts/smoke-skv-ombud.ts.

  uv run python -m api.cli skatteverket cert-to-env <file.p12> info                     # subject, serial, validity; no secrets
  uv run python -m api.cli skatteverket cert-to-env <file.p12> infisical [prod|staging] # infisical secrets set
  uv run python -m api.cli skatteverket cert-to-env <file.p12> clipboard                # one value at a time, for the dashboard
  uv run python -m api.cli skatteverket cert-to-env <file.p12> env-local                # .env, Expisoft TEST certificate only

  uv run python -m api.cli skatteverket smoke-ombud
  uv run python -m api.cli skatteverket smoke-ombud --env /path/to/skv-test.env
  uv run python -m api.cli skatteverket smoke-ombud --huvudman 165566778899 --company <uuid>
  uv run python -m api.cli skatteverket smoke-ombud --djuplank 165566778899 --company <uuid>

cert-to-env turns Expisoft's organisationslegitimation (.p12) into the two values the system auth reads
(api.skatteverket.system_auth.config), each base64 of PEM: the certificate plus chain, and the unencrypted PKCS#8 private
key. The key is never written to disk (except by env-local) or the terminal: each value is piped straight to its target. It
is stored unencrypted because a passphrase kept beside it in the same environment protects nothing. The PIN comes from
$SKV_P12_PIN, the keyring (secret-tool, attributes in $SKV_SECRET_TOOL_ATTRS) or a hidden prompt.

smoke-ombud is the first live call on the platform's ombud identity at Skatteverket (organisationslegitimation + OAuth2
Client Credentials). Tests run the system flow on a stub transport; they cannot tell whether the certificate, client id,
gateway keys, scopes and role codes are ones Skatteverket accepts. Steps, stopping at the first failure with Skatteverket's
answer:

  1. Mint a system token. The token and keys are never printed.
  2. GET /roller: every role code with its description, which of the two behörigheter each one is, and whether the
     register has both codes asked for (a missing one fails the step).
  3. GET /ombud/autentisieratOmbud: who appointed the platform, with role and validity.
  4. --huvudman <orgnr>: read that company's skattekonto (saldo and transactions) on the ombud identity.
  5. --djuplank <orgnr>: mint an "utse ombud" deep link for that company. Nothing changes at Skatteverket until someone
     signs it.

Steps 4 and 5 are calls about one company, so they write a skatteverket_api_audit_log row (null user) to the settings file's
database and need --company <uuid>, the company the org number belongs to. Test or production follows the settings file.
System auth may still be off there: the command switches it to shadow for its own process.
"""

import asyncio
import base64
import importlib
import os
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import fields
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from cryptography import x509
  from cryptography.hazmat.primitives.serialization.pkcs12 import PKCS12PrivateKeyTypes

  from api.settings import Settings

app = typer.Typer(no_args_is_help=True, help="Skatteverket tools (the organisation certificate, the ombud smoke test).")

CERT_NAME = "FORTKNOX_SKATTEVERKET_SYSTEM_CERT_PEM_B64"
KEY_NAME = "FORTKNOX_SKATTEVERKET_SYSTEM_KEY_PEM_B64"
INFISICAL_ENVIRONMENTS = ("prod", "staging")
# The API's own developer settings file (api.settings), where Accounted wrote .env.local.
LOCAL_ENV_FILE = ".env"

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _err(message: str) -> None:
  typer.echo(message, err=True)


def _fail(message: str) -> typer.Exit:
  _err(message)
  return typer.Exit(1)


def _ask(prompt: str) -> str:
  try:
    return input(prompt)
  except EOFError as e:
    raise typer.Exit(1) from e


# ── cert-to-env ───────────────────────────────────────────────────────────────────────────────────────────────────


class Target(StrEnum):
  info = "info"
  infisical = "infisical"
  clipboard = "clipboard"
  env_local = "env-local"


def _read_pin(p12: Path) -> str:
  if pin := os.environ.get("SKV_P12_PIN"):
    return pin
  if shutil.which("secret-tool"):
    attributes = (os.environ.get("SKV_SECRET_TOOL_ATTRS") or "service expisoft cert fortknox").split()
    found = subprocess.run(["secret-tool", "lookup", *attributes], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False)
    if found.returncode == 0 and (pin := found.stdout.rstrip("\n")):
      return pin
  entered: str = typer.prompt(f"PIN for {p12}", hide_input=True, default="", show_default=False, err=True)
  return entered


def _open_p12(p12: Path, pin: str) -> "tuple[PKCS12PrivateKeyTypes | None, list[x509.Certificate]]":
  """The private key and the certificates, the key's own first and its chain after it."""
  from cryptography.exceptions import UnsupportedAlgorithm
  from cryptography.hazmat.primitives.serialization import pkcs12

  try:
    key, certificate, chain = pkcs12.load_key_and_certificates(p12.read_bytes(), pin.encode() or None)
  except (ValueError, UnsupportedAlgorithm) as e:
    raise _fail(f"Could not open {p12}: wrong PIN, or not a PKCS#12 file.") from e
  return key, [*([certificate] if certificate else []), *chain]


def _collect(p12: Path, key: "PKCS12PrivateKeyTypes | None", certificates: "list[x509.Certificate]") -> dict[str, str]:
  """Both values, checked before anything is written, so a missing key never leaves a target with the certificate alone."""
  from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

  if not certificates:
    raise _fail(f"No usable {CERT_NAME} in {p12}: nothing was written.")
  if key is None:
    raise _fail(f"No usable {KEY_NAME} in {p12}: nothing was written.")
  pems = {
    CERT_NAME: b"".join(certificate.public_bytes(Encoding.PEM) for certificate in certificates),
    KEY_NAME: key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()),
  }
  return {name: base64.b64encode(pem).decode() for name, pem in pems.items()}


def _print_info(p12: Path, certificates: "list[x509.Certificate]") -> None:
  from api.skatteverket.system_auth.config import node_subject

  if not certificates:
    raise _fail(f"No certificate in {p12}.")
  certificate = certificates[0]
  typer.echo(f"subject={node_subject(certificate.subject).replace('\n', ', ')}")
  typer.echo(f"issuer={node_subject(certificate.issuer).replace('\n', ', ')}")
  typer.echo(f"serial={certificate.serial_number:X}")
  typer.echo(f"notBefore={certificate.not_valid_before_utc:%Y-%m-%d %H:%M:%S} UTC")
  typer.echo(f"notAfter={certificate.not_valid_after_utc:%Y-%m-%d %H:%M:%S} UTC")


def _to_infisical(values: dict[str, str], environment: str) -> None:
  if not shutil.which("infisical"):
    raise _fail("The infisical CLI is not installed.")
  project = os.environ.get("INFISICAL_PROJECT_ID")
  for name, value in values.items():
    _err(f"Setting {name} in Infisical ({environment})...")
    # `@file` makes the CLI read the value from a file, here its stdin: a value on argv shows in the process list. Its
    # stdout is dropped because older versions print the values they set.
    command = ["infisical", "secrets", "set", f"{name}=@/dev/stdin", f"--env={environment}", "--path=/", *([f"--projectId={project}"] if project else [])]
    if subprocess.run(command, input=value, stdout=subprocess.DEVNULL, text=True, check=False).returncode:
      raise _fail("Failed. Log in with `infisical login` (or set INFISICAL_TOKEN) and name the project in INFISICAL_PROJECT_ID.")
  _err("Done. Redeploy: settings are read at start.")


def _to_clipboard(values: dict[str, str]) -> None:
  if shutil.which("wl-copy"):
    copy, clear = ["wl-copy"], ["wl-copy", "--clear"]
  elif shutil.which("xclip"):
    copy = clear = ["xclip", "-selection", "clipboard"]
  elif shutil.which("pbcopy"):
    copy = clear = ["pbcopy"]
  else:
    raise _fail("No clipboard tool found (wl-copy, xclip or pbcopy).")
  for name, value in values.items():
    subprocess.run(copy, input=value, text=True, check=True)
    _ask(f"Copied {name}. Paste it into Infisical, then press Enter. ")
  subprocess.run(clear, input="", text=True, check=True)
  _err("Clipboard cleared. Redeploy: settings are read at start.")


def _to_env_local(values: dict[str, str]) -> None:
  _err(f"This writes the private key to {LOCAL_ENV_FILE} in plain text.")
  if _ask("Only for Expisoft's TEST certificate. Type 'test' to continue: ") != "test":
    raise _fail("Aborted.")
  file = Path(LOCAL_ENV_FILE)
  # Owner-only before the key goes in, whether the file is new or not.
  file.touch(mode=0o600)
  file.chmod(0o600)
  kept = [line for line in file.read_text().splitlines() if not line.startswith(tuple(f"{name}=" for name in values))]
  file.write_text("".join(f"{line}\n" for line in [*kept, *(f"{name}={value}" for name, value in values.items())]))
  for name in values:
    _err(f"Wrote {name} to {LOCAL_ENV_FILE}.")


@app.command("cert-to-env")
def cert_to_env_command(
  p12: Annotated[Path, typer.Argument(help="Expisoft's organisationslegitimation (.p12).")],
  target: Annotated[Target, typer.Argument(help="Where the two values go; info prints the certificate and no secrets.")],
  environment: Annotated[str, typer.Argument(help="Infisical environment: prod or staging.")] = "prod",
) -> None:
  """Turn the organisation certificate into the two settings the Skatteverket system auth reads."""
  if not p12.is_file():
    raise _fail(f"No such file: {p12}")
  if environment not in INFISICAL_ENVIRONMENTS:
    raise _fail("Infisical environment must be prod or staging.")
  key, certificates = _open_p12(p12, _read_pin(p12))
  if target is Target.info:
    _print_info(p12, certificates)
    return
  values = _collect(p12, key, certificates)
  match target:
    case Target.infisical:
      _to_infisical(values, environment)
    case Target.clipboard:
      _to_clipboard(values)
    case Target.env_local:
      _to_env_local(values)


# ── smoke-ombud ───────────────────────────────────────────────────────────────────────────────────────────────────


def load_smoke_settings(env_file: Path) -> "Settings":
  """The settings of the run. The file is the ONLY source of Skatteverket settings and wins for the rest: inherited
  FORTKNOX_SKATTEVERKET_* values would otherwise fill in what the file lacks and send live calls with mixed values to
  another environment."""
  from pydantic_settings import EnvSettingsSource

  from api.settings import Settings

  class FileFirstSettings(Settings):
    @classmethod
    def settings_customise_sources(cls, settings_cls: Any, init_settings: Any, env_settings: Any, dotenv_settings: Any, file_secret_settings: Any) -> Any:
      assert isinstance(env_settings, EnvSettingsSource)
      env_settings.env_vars = {name: value for name, value in env_settings.env_vars.items() if not name.lower().startswith("fortknox_skatteverket_")}
      return init_settings, dotenv_settings, env_settings, file_secret_settings

  return FileFirstSettings(_env_file=env_file)  # type: ignore[call-arg]


def _use_settings(chosen: "Settings") -> None:
  """Everything in api.skatteverket reads the one `settings` object, so the run's values go into it."""
  from api.settings import Settings, settings

  for name in Settings.model_fields:
    setattr(settings, name, getattr(chosen, name))


def _company_arg(company: str | None) -> str:
  """The company a per-company call is audited against (steps 4 and 5)."""
  if not company or not _UUID_RE.fullmatch(company):
    raise _fail("Steps 4 and 5 need --company <uuid>: the call is audited against that company.")
  return company


def _huvudman(raw: str) -> str:
  """12-digit huvudman; a bare 10-digit org number gets the 16 prefix."""
  digits = re.sub(r"[^0-9]", "", raw)
  if len(digits) == 12:
    return digits
  if len(digits) == 10:
    return f"16{digits}"
  raise _fail(f"Not an org number: {raw}")


def _describe_error(err: Exception) -> str:
  code = getattr(err, "code", None)
  return f"{getattr(err, 'name', type(err).__name__)}{f' {code}' if code else ''}: {err}"


async def _step[T](label: str, run: Callable[[], Awaitable[T]]) -> T:
  try:
    return await run()
  except Exception as err:
    raise _fail(f"\nFAILED at {label}\n  {_describe_error(err)}") from err


def _print_configuration(env_file: str) -> None:
  from api.settings import settings
  from api.skatteverket.ombud_client import get_ombud_api_base_url
  from api.skatteverket.skattekonto_client import get_skattekonto_base_url
  from api.skatteverket.system_auth.config import get_system_cert_info, get_system_scopes, get_system_token_url

  cert = get_system_cert_info()
  certificate = f"{cert.subject.replace('\n', ', ')}, valid to {cert.not_after[:10]}" if cert else "(missing or unreadable)"
  typer.echo(f"Configuration ({env_file})")
  typer.echo(f"  token endpoint   {get_system_token_url() or '(FORTKNOX_SKATTEVERKET_SYSTEM_OAUTH_TOKEN_URL missing)'}")
  typer.echo(f"  client id        {'set' if settings.SKATTEVERKET_SYSTEM_CLIENT_ID else '(FORTKNOX_SKATTEVERKET_SYSTEM_CLIENT_ID missing)'}")
  typer.echo(f"  client secret    {'set (valfritt certifikat)' if settings.SKATTEVERKET_SYSTEM_CLIENT_SECRET else 'not set (utpekat certifikat)'}")
  typer.echo(f"  gateway keys     {'system pair' if settings.SKATTEVERKET_SYSTEM_APIGW_CLIENT_ID else 'shared FORTKNOX_SKATTEVERKET_APIGW_* pair'}")
  typer.echo(f"  scopes           {' '.join(get_system_scopes())}")
  typer.echo(f"  certificate      {certificate}")
  typer.echo(f"  ombud API        {get_ombud_api_base_url()}")
  typer.echo(f"  skattekonto API  {get_skattekonto_base_url()}")


async def _check_roles(session: AsyncSession) -> None:
  from api.skatteverket.ombud_client import OMBUD_ROLE_KEYS, OMBUD_ROLES, classify_ombud_role, get_ombud_role_code, get_ombud_role_descriptions

  roles = await _step("2. GET /roller", lambda: get_ombud_role_descriptions(session))
  typer.echo(f"\n2. {len(roles)} roles:")
  for role in roles:
    key = classify_ombud_role(role["roll"])
    typer.echo(f"  {role['roll']:<12} {role.get('rollbeskrivning') or ''}{f'   <- {key}' if key else ''}")
  missing = [key for key in OMBUD_ROLE_KEYS if not any(classify_ombud_role(role["roll"]) == key for role in roles)]
  for key in OMBUD_ROLE_KEYS:
    code = get_ombud_role_code(key)
    source = "default" if code == OMBUD_ROLES[key]["code"] else f"FORTKNOX_{OMBUD_ROLES[key]['env']}"
    typer.echo(f"  {key} = {code} ({source}){': NOT in /roller' if key in missing else ''}")
  if missing:
    codes, names = ", ".join(map(get_ombud_role_code, missing)), " / ".join(f"FORTKNOX_{OMBUD_ROLES[key]['env']}" for key in missing)
    raise _fail(f"\nFAILED at 2. GET /roller\n  No role {codes} in the register: set the right code in {names}.")


async def run_smoke(session: AsyncSession, *, env_file: str, huvudman: str | None, djuplank: str | None, company: str | None) -> None:
  """main(): prints as it goes and exits 1 at the first failure."""
  from api.settings import settings
  from api.skatteverket.api_client import SYSTEM_AUTH
  from api.skatteverket.audit import SkvAuditActor
  from api.skatteverket.ombud_client import create_utse_ombud_deep_link, list_ombud_grants
  from api.skatteverket.skattekonto_client import get_saldo, get_transaktioner
  from api.skatteverket.system_auth.config import is_system_auth_configured
  from api.skatteverket.system_auth.token_provider import get_system_access_token

  if settings.SKATTEVERKET_SYSTEM_AUTH_MODE in ("", "off"):
    settings.SKATTEVERKET_SYSTEM_AUTH_MODE = "shadow"

  _print_configuration(env_file)
  if not is_system_auth_configured():
    raise _fail("\nSystem auth is not configured: token URL, certificate and key are required.")

  token = await _step("1. token", get_system_access_token)
  typer.echo(f"\n1. Token minted ({len(token)} characters, not printed).")

  await _check_roles(session)

  grants = await _step("3. GET /ombud/autentisieratOmbud", lambda: list_ombud_grants(session, "ombud_register", empty_on_404=True))
  typer.echo(f"\n3. {len(grants)} grants to this ombud:")
  for post in grants:
    until = "tillsvidare" if post.giltig_tom is None else post.giltig_tom
    typer.echo(f"  {post.huvudman}  {post.roll} {post.rollbeskrivning or ''}  giltigFrom {post.giltig_from}  giltigTom {until}")

  if huvudman:
    orgnr = _huvudman(huvudman)
    actor = SkvAuditActor(_company_arg(company), None)
    saldo = await _step(f"4. skattekonto saldo for {orgnr}", lambda: get_saldo(session, SYSTEM_AUTH, orgnr, actor))
    tx = await _step(f"4. skattekonto transaktioner for {orgnr}", lambda: get_transaktioner(session, SYSTEM_AUTH, orgnr, None, actor))
    typer.echo(f"\n4. Skattekonto {orgnr}: saldo fields {', '.join(saldo)}")
    typer.echo(f"   transaktioner response fields {', '.join(field.name for field in fields(tx))}")

  if djuplank:
    orgnr = _huvudman(djuplank)
    actor = SkvAuditActor(_company_arg(company), None)
    link = await _step(f"5. deep link for {orgnr}", lambda: create_utse_ombud_deep_link(session, orgnr, actor))
    typer.echo(f"\n5. Deep link (valid until {link.expires_on}), roles {', '.join(link.roller.values())}:")
    typer.echo(f"   {link.djuplank}")

  typer.echo("\nAll requested steps passed.")


async def _smoke(*, env_file: str, huvudman: str | None, djuplank: str | None, company: str | None) -> None:
  from api.common.db import DBContext, db_context
  from api.common.db.postgres import create_async_engine, create_async_sessionmaker
  from api.settings import settings

  # Connects on the first audit row, so steps 1 to 3 need no database.
  engine = create_async_engine(
    dsn=str(settings.get_postgres_dsn("asyncpg")),
    application_name=f"{settings.ENV.value}.smoke-skv-ombud",
    pool_size=1,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
    command_timeout=settings.DATABASE_COMMAND_TIMEOUT_SECONDS,
  )
  try:
    with db_context(DBContext(actor_type="system", actor_label="api.cli skatteverket smoke-ombud")):
      async with create_async_sessionmaker(engine)() as session:
        await run_smoke(session, env_file=env_file, huvudman=huvudman, djuplank=djuplank, company=company)
  finally:
    await engine.dispose()


@app.command("smoke-ombud")
def smoke_ombud_command(
  env: Annotated[Path, typer.Option("--env", envvar="ENV_FILE", help="Settings file: the only source of FORTKNOX_SKATTEVERKET_* values.")] = Path(".env"),
  huvudman: Annotated[str | None, typer.Option("--huvudman", help="Read this org number's skattekonto (step 4).")] = None,
  djuplank: Annotated[str | None, typer.Option("--djuplank", help="Mint an utse ombud deep link for this org number (step 5).")] = None,
  company: Annotated[str | None, typer.Option("--company", help="The company steps 4 and 5 are audited against.")] = None,
) -> None:
  """Make the first live calls on the platform's ombud identity at Skatteverket. Reads only there, plus the deep link."""
  try:
    env.read_text()
  except (OSError, UnicodeDecodeError) as e:
    raise _fail(f"Cannot read {env}: {e}") from e
  # First: api.common.dates and api.common.invariants import each other, and only resolve when entered through the models.
  importlib.import_module("api.models")
  _use_settings(load_smoke_settings(env))
  asyncio.run(_smoke(env_file=str(env), huvudman=huvudman, djuplank=djuplank, company=company))
