"""The simulated company never leaves this machine (tests/sim/network.ts). Every HTTP request of the build and the tests
goes through httpx: the Skatteverket tax table API is answered from a fixture of the official tables, VIES calls every
simulated VAT number valid, and anything else fails at once, so a tool that starts calling out shows up as a failed run
instead of a slow or flaky one. Postgres and Redis are not HTTP, and files stay in a local folder."""

from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import httpx
from api.tests.sim.answer_key import TAX_TABLES

TAX_TABLE_HOST = "skatteverket.entryscape.net"
VIES_HOST = "ec.europa.eu"


def _tax_table_response(url: httpx.URL) -> httpx.Response:
  year, table = url.params.get("år", ""), url.params.get("tabellnr", "")
  sections = TAX_TABLES.get(year, {}).get(table, {})
  rows = sections.get("percent" if url.params.get("antal dgr") == "30%" else "amount", [])
  results = [
    {
      "år": year,
      "tabellnr": table,
      "inkomst fr.o.m.": str(start),
      "inkomst t.o.m.": "" if end == 0 else str(end),
      "kolumn 1": str(column1),
    }
    for start, end, column1 in rows
  ]
  return httpx.Response(200, json={"results": results, "resultCount": len(results)})


def _answer(request: httpx.Request) -> httpx.Response:
  if request.url.host == TAX_TABLE_HOST:
    return _tax_table_response(request.url)
  if request.url.host == VIES_HOST:
    return httpx.Response(200, json={"isValid": True, "name": "---", "address": "---"})
  raise httpx.ConnectError(f"simulated company: no network outside this machine ({request.url.host})", request=request)


@contextmanager
def sim_network() -> Iterator[None]:
  """Patched on the transports, under every client: the app's shared one and any a service opens for itself."""

  async def answer_async(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
    return _answer(request)

  def answer(_: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
    return _answer(request)

  with (
    patch.object(httpx.AsyncHTTPTransport, "handle_async_request", answer_async),
    patch.object(httpx.HTTPTransport, "handle_request", answer),
  ):
    yield
