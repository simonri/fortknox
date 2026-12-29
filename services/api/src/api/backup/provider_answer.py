"""Reading what a storage provider answered, as fetch's Response does."""

from typing import Any

import httpx

from api.common.js_json import json_parse


async def read_json(response: httpx.Response) -> Any:
  return json_parse(await response.aread())


async def read_text(response: httpx.Response) -> str:
  return (await response.aread()).decode("utf-8", errors="replace").removeprefix("\ufeff")
