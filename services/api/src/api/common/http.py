"""Response header helpers (port of lib/api/private-no-store.ts)."""

from starlette.responses import Response

PRIVATE_NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}


def private_no_store[R: Response](response: R) -> R:
  response.headers["Cache-Control"] = "private, no-store"
  return response
