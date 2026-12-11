"""The answer of a route that returns a file (port of lib/api/file-response.ts).

A report PDF or XLSX, an SIE file, a payment file, an archive. The Content-Disposition header goes through
content_disposition(), which encodes the name as RFC 6266/5987 expect: a raw `filename="{name}"` cannot carry a
character above U+00FF (header values are Latin-1) and breaks on a quote, turning the export into a 500.
"""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass
from typing import Literal

from fastapi import Response
from starlette.responses import StreamingResponse

from api.common.content_disposition import content_disposition


def file_response(
  body: bytes | str | AsyncIterable[bytes],
  *,
  filename: str,
  content_type: str,
  disposition: Literal["attachment", "inline"] = "attachment",
  cache_control: str | None = None,
  headers: dict[str, str] | None = None,
) -> Response:
  """200 with the file. `filename` may hold any Unicode; `disposition` 'attachment' saves the file, 'inline' lets the
  browser show it; Cache-Control is set only when given; `headers` are any further headers the route answers with."""
  all_headers = {
    "Content-Type": content_type,
    "Content-Disposition": content_disposition(disposition, filename),
    **({"Cache-Control": cache_control} if cache_control else {}),
    **(headers or {}),
  }
  if isinstance(body, bytes | str):
    return Response(content=body, status_code=200, headers=all_headers)
  return StreamingResponse(body, status_code=200, headers=all_headers)


@dataclass(frozen=True, slots=True)
class StreamedBodyHooks:
  on_end: Callable[[int], None] | None = None
  """The last byte went out."""
  on_error: Callable[[BaseException, int], None] | None = None
  """The source failed part way: the response is cut off and the client sees a failed download."""
  on_cancel: Callable[[int], None] | None = None
  """The client went away before the end."""


async def streamed_body(chunks: AsyncIterable[bytes], hooks: StreamedBodyHooks | None = None) -> AsyncIterator[bytes]:
  """A response body (for StreamingResponse) read from `chunks` only as fast as the client takes it, for a file too
  large to build in memory first (the complete archive). The next chunk is asked for once the previous one has been
  handed on, so a slow client holds the source back instead of filling memory, and a client that leaves ends the
  source."""
  hooks = hooks or StreamedBodyHooks()
  source = aiter(chunks)
  sent = 0
  while True:
    try:
      chunk = await anext(source)
    except StopAsyncIteration:
      if hooks.on_end:
        hooks.on_end(sent)
      return
    except Exception as error:
      if hooks.on_error:
        hooks.on_error(error, sent)
      raise
    sent += len(chunk)
    try:
      yield chunk
    except (GeneratorExit, asyncio.CancelledError):
      if hooks.on_cancel:
        hooks.on_cancel(sent)
      aclose = getattr(source, "aclose", None)
      if aclose is not None:
        await aclose()
      raise
