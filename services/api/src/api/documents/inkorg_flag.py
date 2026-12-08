"""Stub of Accounted's src/lib/inkorg/flag.ts isInkorgV2Enabled (documents.api.06), read by the dashboard's nav
rollouts (api.web_shell.nav_rollouts, needed by web_shell.delta.01). PLAN 4.10."""

from api.common.port_stub import PortStub


def is_inkorg_v2_enabled(company_id: str | None) -> bool:
  """The new Inkorg page's rollout (INKORG_V2_COMPANY_IDS)."""
  raise PortStub("src/lib/inkorg/flag.ts:isInkorgV2Enabled")
