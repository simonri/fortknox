"""One value of the query string, read as the TS routes read it."""

from fastapi import Request


def search_param(request: Request, name: str) -> str | None:
  """URLSearchParams.get: the first value of a repeated key (Starlette's QueryParams.get returns the last)."""
  values = request.query_params.getlist(name)
  return values[0] if values else None
