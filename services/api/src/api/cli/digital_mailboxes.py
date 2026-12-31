"""channels' script (channels.script.01): scripts/digital-mailboxes/probe.ts.

  uv run python -m api.cli digital-mailboxes kivra-companies [orgnr]
      Partner API: token, then the company key for an organisationsnummer (default: Kivra's sandbox test company), i.e. whether
      that company has activated Fortknox at Kivra.
  uv run python -m api.cli digital-mailboxes kivra-inbox <companyKey>
      Partner API: lists the company's content (keys, dates, subjects).
  uv run python -m api.cli digital-mailboxes kivra-match <tenantKey> <orgnr|personnummer>
      Tenant API: whether the recipient is reachable from the tenant.
  uv run python -m api.cli digital-mailboxes billo-token
      Partner API: exchanges the API key and prints the granted scope.
  uv run python -m api.cli digital-mailboxes billo-sender-token
      Sender API: client credentials token, prints the granted scope.

The first live contact with each sandbox, through the same clients the app uses (api.notifications.digital_mailboxes), with the
FORTKNOX_KIVRA_* and FORTKNOX_BILLO_* settings. Read-only; nothing touches Fortknox's database. Refuses to run against a production
environment. Credentials are never printed.
"""

import asyncio
import re
from collections.abc import Coroutine
from typing import Annotated, Any

import typer

app = typer.Typer(no_args_is_help=True, help="Kivra and Billo sandbox probes.")

KIVRA_SANDBOX_TEST_COMPANY = "4420059208"


class ProbeError(Exception):
  """Why a probe did not run: a missing setting or argument, or a production environment."""


def _run(probe: Coroutine[Any, Any, None]) -> None:
  try:
    asyncio.run(probe)
  except Exception as err:
    typer.echo(str(err), err=True)
    raise typer.Exit(1) from err


def _provider(provider_id: str) -> dict[str, Any]:
  """The configured provider, or an empty one. Either provider in production stops every probe."""
  from api.notifications.digital_mailboxes.providers import get_digital_mailbox_providers

  providers = get_digital_mailbox_providers()
  if any(provider["config"]["environment"] == "production" for provider in providers.values()):
    raise ProbeError("The probe runs against the sandboxes only.")
  return providers.get(provider_id) or {"config": {}, "receiver": None, "sender": None}


def _said(value: Any, missing: str) -> str:
  from api.common.js_error import js_str

  return missing if value is None else js_str(value)


async def _kivra_companies(org_number: str) -> None:
  receiver = _provider("kivra")["receiver"]
  if not receiver:
    raise ProbeError("Set FORTKNOX_KIVRA_PARTNER_CLIENT_ID, FORTKNOX_KIVRA_PARTNER_CLIENT_SECRET and FORTKNOX_KIVRA_ONBOARDING_URL.")
  key = await receiver.find_company_key(org_number)
  typer.echo(f"company {org_number} has activated Fortknox: company_key {key}" if key else f"company {org_number} has not activated Fortknox at Kivra")


async def _kivra_inbox(company_key: str) -> None:
  receiver = _provider("kivra")["receiver"]
  if not receiver or not company_key:
    raise ProbeError("Usage: kivra-inbox <companyKey> (with the partner client set).")
  account = {"accountRef": company_key, "mailboxRef": None}
  listed = await receiver.list_documents(account, None)
  typer.echo(f"{len(listed)} content item(s)")
  for item in listed[:20]:
    content = await receiver.get_document(account, item["ref"])
    document = content["document"]
    typer.echo(f"{item['ref']}  {_said(item['receivedAt'], '-')}  {document['kind']}  {_said(document['subject'], '')}  {len(content['files'])} file(s)")


async def _kivra_match(tenant_key: str, recipient_id: str) -> None:
  from api.notifications.digital_mailboxes.identifiers import personnummer12

  sender = _provider("kivra")["sender"]
  if not sender or not tenant_key or not recipient_id:
    raise ProbeError("Usage: kivra-match <tenantKey> <orgnr|personnummer> (with FORTKNOX_KIVRA_CLIENT_ID and FORTKNOX_KIVRA_CLIENT_SECRET set).")
  personnummer = personnummer12(recipient_id) if len(re.sub(r"[^0-9]", "", recipient_id)) == 12 else None
  recipient = {"kind": "person", "personnummer": personnummer} if personnummer else {"kind": "company", "orgNumber": recipient_id}
  typer.echo("reachable" if await sender.is_reachable(tenant_key, recipient) else "not reachable")


async def _billo_token() -> None:
  from api.notifications.digital_mailboxes.http import provider_request

  config = _provider("billo")["config"]
  if not config.get("partnerApiKey"):
    raise ProbeError("Set FORTKNOX_BILLO_PARTNER_API_KEY.")
  answer = await provider_request(
    "billo",
    method="POST",
    url=f"{config['hosts']['partner']}/v1/auth/token",
    headers={"x-api-key": config["partnerApiKey"]},
    description="partner token",
  )
  typer.echo(f'partner token issued: scope "{_said(answer.fields.get("scope"), "")}", expires in {_said(answer.fields.get("expiresIn"), "?")} s')


async def _billo_sender_token() -> None:
  from api.notifications.digital_mailboxes.http import provider_request

  config = _provider("billo")["config"]
  client = config.get("sender")
  if not client:
    raise ProbeError("Set FORTKNOX_BILLO_SENDER_CLIENT_ID and FORTKNOX_BILLO_SENDER_CLIENT_SECRET.")
  answer = await provider_request(
    "billo",
    method="POST",
    url=config["hosts"]["identity"],
    form={"grant_type": "client_credentials", "client_id": client["clientId"], "client_secret": client["clientSecret"]},
    description="sender token",
  )
  typer.echo(f'sender token issued: scope "{_said(answer.fields.get("scope"), "")}", expires in {_said(answer.fields.get("expires_in"), "?")} s')


@app.command("kivra-companies")
def kivra_companies(org_number: Annotated[str, typer.Argument(metavar="[ORGNR]")] = KIVRA_SANDBOX_TEST_COMPANY) -> None:
  """Whether a company (default: Kivra's sandbox test company) has activated Fortknox at Kivra."""
  _run(_kivra_companies(org_number))


@app.command("kivra-inbox")
def kivra_inbox(company_key: Annotated[str, typer.Argument(metavar="COMPANY_KEY")] = "") -> None:
  """List a company's content at Kivra: the first 20 with key, date, kind and subject."""
  _run(_kivra_inbox(company_key))


@app.command("kivra-match")
def kivra_match(
  tenant_key: Annotated[str, typer.Argument(metavar="TENANT_KEY")] = "",
  recipient_id: Annotated[str, typer.Argument(metavar="ORGNR|PERSONNUMMER")] = "",
) -> None:
  """Whether a company or a person is reachable from the tenant at Kivra."""
  _run(_kivra_match(tenant_key, recipient_id))


@app.command("billo-token")
def billo_token() -> None:
  """Exchange Billo's partner API key for a token and print its scope."""
  _run(_billo_token())


@app.command("billo-sender-token")
def billo_sender_token() -> None:
  """Get a Billo sender token (client credentials) and print its scope."""
  _run(_billo_sender_token())
