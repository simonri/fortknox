"""The answer of a route that returns a file (port of src/lib/api/file-response.ts, platform.api.09; ported early by
tenancy.delta.01 for GET /company/{id}/migration-reset/archive, its test stays with platform.api.09).

The Content-Disposition header goes through content_disposition(), which encodes the name as RFC 6266/5987 expect: a
raw `filename="${name}"` breaks the header on a quote or any character above U+00FF.
"""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Callable
from typing import Literal

from starlette.responses import Response, StreamingResponse

from api.common.content_disposition import content_disposition


def file_response(
  body: bytes | AsyncIterable[bytes],
  *,
  filename: str,
  content_type: str,
  disposition: Literal["inline", "attachment"] = "attachment",
  cache_control: str | None = None,
  headers: dict[str, str] | None = None,
) -> Response:
  """fileResponse: the file under `filename` ('attachment' saves it, 'inline' lets the browser show it). Cache-Control
  is set only when given; `headers` are any further headers the route answers with."""
  all_headers = {
    "Content-Type": content_type,
    "Content-Disposition": content_disposition(disposition, filename),
    **({"Cache-Control": cache_control} if cache_control else {}),
    **(headers or {}),
  }
  if isinstance(body, bytes):
    return Response(body, status_code=200, headers=all_headers)
  return StreamingResponse(body, status_code=200, headers=all_headers)


async def streamed_body(
  chunks: AsyncIterable[bytes],
  *,
  on_end: Callable[[int], None] | None = None,
  on_error: Callable[[BaseException, int], None] | None = None,
  on_cancel: Callable[[int], None] | None = None,
) -> AsyncIterator[bytes]:
  """streamedBody: a body read from `chunks` only as fast as the client takes it, for a file too large to build in
  memory first. The next chunk is asked for once the previous one has been handed on, so a slow client holds the
  source back, and a client that leaves ends the source. `on_end` (the last byte went out), `on_error` (the source
  failed part way: the client sees a cut-off download) and `on_cancel` (the client went away) get the bytes sent."""
  sent = 0
  try:
    async for chunk in chunks:
      sent += len(chunk)
      yield chunk
  except (asyncio.CancelledError, GeneratorExit):
    if on_cancel:
      on_cancel(sent)
    close = getattr(chunks, "aclose", None)
    if close is not None:
      await close()
    raise
  except Exception as error:
    if on_error:
      on_error(error, sent)
    raise
  if on_end:
    on_end(sent)
