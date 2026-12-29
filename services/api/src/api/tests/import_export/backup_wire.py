"""The storage providers' HTTP, for the cloud backup tests: the real fetch, against answers queued here in place of the
network. The TS tests replaced globalThis.fetch."""

import json
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from api.common import fetch as fetch_module

type Answer = httpx.Response | Exception


class Wire:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.requests: list[httpx.Request] = []
    self._answers: list[Answer] = []
    self._always: Callable[[], Answer] | None = None
    client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer), timeout=None)
    monkeypatch.setattr(fetch_module, "_client", client)

  def answers(self, *answers: Answer) -> None:
    self._answers.extend(answers)

  def always(self, make: Callable[[], Answer]) -> None:
    """What every request gets once the queued answers are used."""
    self._always = make

  def _answer(self, request: httpx.Request) -> httpx.Response:
    self.requests.append(request)
    if not self._answers and self._always is None:
      raise AssertionError(f"unexpected {request.method} {request.url}")
    answer = self._answers.pop(0) if self._answers else self._always()  # type: ignore[misc]
    if isinstance(answer, Exception):
      raise answer
    return answer

  def urls(self) -> list[str]:
    return [str(request.url) for request in self.requests]

  def headers(self, name: str) -> list[str | None]:
    return [request.headers.get(name) for request in self.requests]

  def form(self, index: int) -> dict[str, str]:
    return dict(parse_qsl(self.requests[index].content.decode()))


def answer(body: Any, status: int = 200) -> httpx.Response:
  return httpx.Response(status, content=json.dumps(body), headers={"Content-Type": "application/json"})


class File:
  """A file as an upload reads it: in parts of `part_size` bytes, from the start on each read."""

  def __init__(self, data: bytes, part_size: int | None = None) -> None:
    self.data, self.part_size = data, part_size or max(1, len(data))
    self.reads = self.closed = 0

  async def __call__(self) -> AsyncIterator[bytes]:
    self.reads += 1
    try:
      for at in range(0, len(self.data), self.part_size):
        yield self.data[at : at + self.part_size]
    finally:
      self.closed += 1
