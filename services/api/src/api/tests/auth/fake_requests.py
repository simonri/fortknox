"""Starlette requests built from a URL and headers, as the TS tests built `new Request(url, { headers })`."""

from urllib.parse import urlsplit

from starlette.requests import Request


def make_request(url: str, headers: dict[str, str] | None = None, *, method: str = "GET") -> Request:
  """A request for `url`. Like the Fetch API, the Host header defaults to the URL's host unless one is given."""
  parts = urlsplit(url)
  given = {k.lower(): v for k, v in (headers or {}).items()}
  given.setdefault("host", parts.netloc)
  return Request(
    {
      "type": "http",
      "method": method,
      "scheme": parts.scheme,
      "path": parts.path or "/",
      "raw_path": (parts.path or "/").encode(),
      "query_string": parts.query.encode(),
      "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in given.items()],
      "server": (parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)),
      "client": ("127.0.0.1", 1234),
    }
  )
