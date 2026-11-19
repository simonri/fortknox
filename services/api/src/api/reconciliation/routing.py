"""The reconciliation router and the response helpers its route modules share (endpoints, bank_endpoints,
account_endpoints). api.reconciliation.endpoints imports the other route modules, so including its `router` includes
every reconciliation route."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

router = APIRouter(tags=["reconciliation"])


def json_response(body: Any, status: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(body), status_code=status)


def error_response(message: str, status: int, **extra: Any) -> JSONResponse:
  return json_response({"error": message, **extra}, status)


def search_param(request: Request, key: str) -> str | None:
  """URLSearchParams.get: the FIRST value of a repeated key (Starlette's .get answers the last)."""
  return next((value for name, value in request.query_params.multi_items() if name == key), None)
