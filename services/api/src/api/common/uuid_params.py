"""Path parameters that name a uuid row: with_route_context's `uuid_params` (port of lib/api/uuid-params.ts).

A dynamic segment such as `{id}` reaches the handler as whatever the URL carried: `/bookkeeping/new`, typed by hand,
asked the verifikat routes about `new`. A value that is not a uuid names no row, but in a filter on a uuid column
Postgres refuses it outright (22P02, invalid input syntax for type uuid), and a route's error branch answered that as a
500. Checked before the handler runs, the route answers its own not-found instead. Only the parameter is judged: a
22P02 raised by anything else the handler does still surfaces as the error it is.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common.invariants.uuid import is_uuid

# Each path parameter that names a uuid row, with the code its route answers for a row that is not there: a
# registered 404 such as ASSET_NOT_FOUND, or NOT_FOUND where the route has no code of its own.
type UuidParamCodes = Mapping[str, str | None]


@dataclass(frozen=True, slots=True)
class MalformedUuidParam:
  param: str
  code: str


def malformed_uuid_param(values: Mapping[str, Any] | None, declared: UuidParamCodes | None) -> MalformedUuidParam | None:
  """The first declared parameter whose value is not a uuid, with its code; None when every declared parameter holds
  one. A declared parameter the request does not carry names no row either."""
  if not declared:
    return None
  for param, code in declared.items():
    if code and not is_uuid((values or {}).get(param)):
      return MalformedUuidParam(param=param, code=code)
  return None
