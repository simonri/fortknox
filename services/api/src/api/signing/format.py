"""Signing moments the way a Swedish reader says them, in Stockholm time (src/lib/signing/format.ts).

Stub (PLAN 4.10): needed by platform.api.09 (api.mailer.signing_completed_templates); corporate.api.07 ports the file.
"""

from api.common.port_stub import PortStub


def format_signing_moment(iso: str) -> str:
  """ "17 oktober 2026 kl. 14:05"."""
  raise PortStub("src/lib/signing/format.ts:formatSigningMoment")


def format_signing_short_moment(iso: str) -> str:
  """ "29 okt 2026, 09:21"."""
  raise PortStub("src/lib/signing/format.ts:formatSigningShortMoment")
