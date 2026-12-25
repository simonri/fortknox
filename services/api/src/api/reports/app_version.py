"""The running software version (port of src/lib/reports/app-version.ts), stamped on the räkenskapsinformation that BFNAR 2013:2
p. 9.16 wants dated. The deployed commit is FORTKNOX_RELEASE, where Accounted read VERCEL_GIT_COMMIT_SHA."""

from api.settings import settings


def current_app_version() -> str | None:
  """currentAppVersion: the commit's first 12 characters, None off a deploy rather than a made-up value."""
  return settings.RELEASE[:12] if settings.RELEASE else None
