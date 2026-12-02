"""Stub of Accounted's src/lib/legal/acceptance.ts readAcceptanceState (workspace.api.02), read by the dashboard
layout (needed by web_shell.delta.01). PLAN 4.10."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def read_acceptance_state(session: AsyncSession, user_id: UUID) -> dict[str, Any]:
  """{pending: the legal documents not accepted at their current version, analyticsConsent:
  user_preferences.analytics_consent (None when never asked)}."""
  raise PortStub("src/lib/legal/acceptance.ts:readAcceptanceState")
