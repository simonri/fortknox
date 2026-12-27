"""Port of src/extensions/general/skatteverket/__tests__/skv-unreachable.test.ts: which failed calls mean "Skatteverket did not answer,
try again" and which are a fault waiting does not cure. The errors are built as httpx raises them, with undici's causes in Python's terms;
the last class makes real fetches, so a client that words a cause differently turns this red."""

import asyncio
import errno
import socket
import ssl
from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from api.common import fetch as fetch_module
from api.common.abort import DOMException
from api.common.fetch_with_timeout import FetchTimeoutError, FetchWithTimeoutOptions, fetch_with_timeout
from api.skatteverket.api_client import as_skv_unavailable, skv_unreachable


def failed(error: Exception, cause: BaseException | None = None) -> Exception:
  error.__cause__ = cause
  return error


def with_code(code: str) -> Exception:
  cause = Exception(code)
  cause.code = code  # type: ignore[attr-defined]
  return cause


def refused_certificate(verify_code: int) -> Exception:
  cause = ssl.SSLCertVerificationError(1, "certificate verify failed")
  cause.verify_code = verify_code
  return failed(httpx.ConnectError("certificate verify failed"), cause)


@pytest.mark.parametrize(
  "err",
  [
    pytest.param(FetchTimeoutError("Skatteverket timed out"), id="the call timed out"),
    pytest.param(DOMException("This operation was aborted", "AbortError"), id="the call was aborted"),
    pytest.param(failed(httpx.ConnectError(""), ConnectionRefusedError(errno.ECONNREFUSED, "refused")), id="refused"),
    pytest.param(
      failed(httpx.ConnectError(""), failed(OSError("All connection attempts failed"), ExceptionGroup("", [ConnectionRefusedError()]))),
      id="refused on every address",
    ),
    pytest.param(failed(httpx.ReadError(""), ConnectionResetError(errno.ECONNRESET, "reset")), id="reset"),
    pytest.param(failed(httpx.ConnectError(""), TimeoutError(errno.ETIMEDOUT, "timed out")), id="ETIMEDOUT"),
    pytest.param(failed(httpx.ConnectError(""), socket.gaierror(socket.EAI_AGAIN, "try again")), id="DNS did not answer"),
    pytest.param(httpx.ConnectTimeout(""), id="connect timeout"),
    pytest.param(httpx.RemoteProtocolError("Server disconnected without sending a response."), id="other side closed"),
    pytest.param(httpx.ReadTimeout(""), id="headers timeout"),
    pytest.param(httpx.ConnectError(""), id="no cause at all"),
    pytest.param(failed(httpx.ConnectError(""), Exception("something new")), id="a cause with an unknown message"),
    pytest.param(failed(httpx.ConnectError(""), with_code("UND_ERR_SOMETHING_NEW")), id="a cause with an unknown code"),
    pytest.param(TypeError("fetch failed"), id="the fetch's own failure without a cause"),
  ],
)
def test_transient_skatteverket_did_not_answer(err: Exception) -> None:
  assert skv_unreachable(as_skv_unavailable(err))


@pytest.mark.parametrize(
  "err",
  [
    pytest.param(failed(TypeError("fetch failed"), Exception("unexpected redirect")), id="a refused redirect"),
    pytest.param(failed(httpx.ConnectError(""), socket.gaierror(socket.EAI_NONAME, "Name or service not known")), id="a host that does not resolve"),
    pytest.param(refused_certificate(10), id="an expired certificate"),
    pytest.param(refused_certificate(9), id="a certificate not yet valid"),
    pytest.param(refused_certificate(21), id="an unverifiable leaf certificate"),
    pytest.param(refused_certificate(20), id="a missing local issuer certificate"),
    pytest.param(refused_certificate(19), id="a self-signed certificate in the chain"),
    pytest.param(refused_certificate(18), id="a self-signed certificate"),
    pytest.param(refused_certificate(62), id="a certificate for another host"),
    pytest.param(httpx.UnsupportedProtocol("Request URL is missing an 'http://' or 'https://' protocol."), id="an invalid URL"),
    pytest.param(TypeError("Failed to parse URL from not a url"), id="a URL the fetch cannot parse"),
    pytest.param(RuntimeError("fetch failed"), id="any other error"),
  ],
)
def test_a_fault_waiting_does_not_cure(err: Exception) -> None:
  assert as_skv_unavailable(err) is err
  assert not skv_unreachable(err)


def test_a_platform_error_that_did_not_come_through_the_transport() -> None:
  assert not skv_unreachable(FetchTimeoutError("Skatteverket timed out"))
  assert not skv_unreachable(failed(httpx.ConnectError(""), ConnectionRefusedError()))


@pytest.mark.asyncio
class TestOverRealFetches:
  @pytest_asyncio.fixture(autouse=True)
  async def own_client(self, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The shared client belongs to the event loop that first used it."""
    monkeypatch.setattr(fetch_module, "_client", None)
    yield
    if fetch_module._client is not None:
      await fetch_module._client.aclose()

  async def failure_of(self, url: str) -> Exception:
    with pytest.raises((TypeError, httpx.TransportError)) as raised:
      await fetch_with_timeout(url, {"redirect": "error"}, FetchWithTimeoutOptions(timeout_ms=5_000, description="test"))
    return raised.value

  async def test_a_307_answer_is_a_fault(self) -> None:
    async def redirect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
      await reader.readuntil(b"\r\n\r\n")
      writer.write(b"HTTP/1.1 307 Temporary Redirect\r\nLocation: http://127.0.0.1/elsewhere\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
      await writer.drain()
      writer.close()

    async with await asyncio.start_server(redirect, "127.0.0.1", 0) as server:
      failure = await self.failure_of(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/")
    assert not skv_unreachable(as_skv_unavailable(failure))

  async def test_a_refused_connection_did_not_answer(self) -> None:
    # A port that was free a moment ago: nothing listens there now.
    with socket.socket() as probe:
      probe.bind(("127.0.0.1", 0))
      port = probe.getsockname()[1]
    assert skv_unreachable(as_skv_unavailable(await self.failure_of(f"http://127.0.0.1:{port}/")))
