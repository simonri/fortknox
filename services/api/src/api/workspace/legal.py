"""Legal-document acceptance (src/lib/legal/acceptance.ts, workspace.api.02).

Stub until workspace ports it (docs/port/manifest/stubs/auth.csv). The real port records every accepted document at
its current version for the new account (legal_acceptances, method 'signup', company_id NULL), answers False on
self-hosted, and never raises: a failed write is logged with the user id and the signup goes on.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

# Every legal page path, earlier versions included; the session gate serves these without a session. The value of
# src/lib/legal/documents.ts LEGAL_PATHS (the LEGAL_DOCUMENTS paths and previousVersionPaths), copied ahead of
# workspace by auth.delta.03 (RULINGS 1; pinned by tests/auth/test_tenancy_stub_values.py).
LEGAL_PATHS: tuple[str, ...] = ("/terms", "/terms/2026-10-22", "/privacy", "/dpa", "/subprocessors")


async def record_signup_acceptances(session: AsyncSession, user_id: UUID) -> bool:
  raise PortStub("src/lib/legal/acceptance.ts:recordSignupAcceptances")


async def store_analytics_consent(session: AsyncSession, user_id: UUID, granted: bool) -> None:
  """storeAnalyticsConsent: upsert user_preferences (user_id, analytics_consent, analytics_consent_at now) on user_id;
  raises on a failed write (the TS threw `Failed to store analytics consent: <message>`)."""
  raise PortStub("src/lib/legal/acceptance.ts:storeAnalyticsConsent")
