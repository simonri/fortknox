"""src/lib/invoices/transports/index.ts (invoicing.api.13): registers the Peppol Access Point adapters the environment
configures. Core ships the Qvalia adapter (api.invoices.transports.qvalia); a self-hosted instance in connector mode
gets the connector transport (api.invoices.transports.connector). `PEPPOL_TRANSPORT_PROVIDER` still decides which
registered adapter the product may use, so an adapter can be configured without being switched on.

Called once at process start by api.common.init.ensure_initialized (Accounted's lib/init.ts).
"""

from collections.abc import Mapping

from sqlalchemy import text

from api.common.db.postgres import AsyncSessionMaker
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.invoices.peppol_transport import CONNECTOR_PEPPOL_PROVIDER, PeppolParticipant, PeppolTransport, register_peppol_transport_if_absent
from api.invoices.transports.connector import ConnectorTransportDeps, create_connector_peppol_transport
from api.invoices.transports.qvalia import QVALIA_PROVIDER, create_qvalia_transport, read_qvalia_config_from_env
from api.mcp import service as connect

_sessionmaker: AsyncSessionMaker | None = None
_WHITESPACE = js_re(r"\s")


def _lookup_sessionmaker() -> AsyncSessionMaker:
  """A session of the lookups' own (Accounted's service-role client): the transport's read methods run outside any
  request, and the rows they resolve belong to whichever company made the submission."""
  global _sessionmaker
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _sessionmaker


async def connector_company_for_submission(provider_submission_id: str) -> str | None:
  """The instance company that made a connector submission. The hosted connector binds submissions and registrations
  to the instance company that made them, and PeppolTransport's read methods carry no tenant."""
  async with _lookup_sessionmaker()() as session:
    return (
      await session.execute(
        text("SELECT company_id::text FROM peppol_deliveries WHERE provider = :p AND provider_submission_id = :s LIMIT 1"),
        {"p": CONNECTOR_PEPPOL_PROVIDER, "s": provider_submission_id},
      )
    ).scalar_one_or_none()


async def connector_company_for_participant(participant: PeppolParticipant) -> str | None:
  """The instance company holding a pending or registered connector registration of `participant`."""
  async with _lookup_sessionmaker()() as session:
    return (
      await session.execute(
        text("""
          SELECT company_id::text FROM peppol_registrations
          WHERE provider = :p AND participant_scheme = :scheme AND participant_identifier = :identifier AND status IN ('pending', 'registered')
          LIMIT 1
        """),
        {"p": CONNECTOR_PEPPOL_PROVIDER, "scheme": participant.scheme, "identifier": _WHITESPACE.sub("", participant.identifier)},
      )
    ).scalar_one_or_none()


def _peppol_connector_mode() -> Mapping[str, str] | None:
  try:
    return connect.peppol_connector_mode()
  except PortStub:
    # mcp's connector routing is not ported yet: no connector key can be configured, so no connector mode.
    return None


def register_configured_peppol_transports(env: Mapping[str, str | None] | None = None) -> list[PeppolTransport]:
  """Register the adapters the environment configures, each once; returns the ones this call registered. `env` is
  the Qvalia adapter's environment (the settings when None)."""
  registered: list[PeppolTransport] = []

  def qvalia() -> PeppolTransport | None:
    qvalia_config = read_qvalia_config_from_env(env)
    return create_qvalia_transport(qvalia_config) if qvalia_config is not None else None

  # Self-hosted instance in connector mode (connector key, no own Qvalia keys): reach the access point through the
  # hosted proxy. Hosted has its own keys, so the connector mode is None there and nothing changes.
  def connector() -> PeppolTransport | None:
    upstream = _peppol_connector_mode()
    if not upstream:
      return None
    return create_connector_peppol_transport(
      upstream, ConnectorTransportDeps(company_for=connector_company_for_submission, company_for_participant=connector_company_for_participant)
    )

  for provider, create in ((QVALIA_PROVIDER, qvalia), (CONNECTOR_PEPPOL_PROVIDER, connector)):
    transport = register_peppol_transport_if_absent(provider, create)
    if transport is not None:
      registered.append(transport)

  return registered
