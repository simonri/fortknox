"""The language the app renders in, read off the request's cookies (localeFromCookieHeader in src/i18n/config.ts)."""

from typing import Final

from fastapi import Request

from api.agent.ask.errors import Locale

LOCALE_COOKIE: Final = "gnubok-locale"


def locale_from_cookies(request: Request) -> Locale:
  """Swedish without the cookie, and for a value it does not know."""
  for part in request.headers.get("cookie", "").split(";"):
    name, found, value = part.partition("=")
    if found and name.strip() == LOCALE_COOKIE:
      return "en" if value.strip() == "en" else "sv"
  return "sv"
