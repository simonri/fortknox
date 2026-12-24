"""The dashboard employee routes' answer to a refused employee command (port of
src/lib/salary/employee-command-response.ts, ported early by salary.delta.01): the flat `{ error }` body the salary pages
read, in Swedish. v1 and MCP phrase the same codes through their own envelopes."""

from collections.abc import Mapping
from typing import Any

from fastapi.responses import JSONResponse

from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry


def employee_command_error_response(result: Mapping[str, Any]) -> JSONResponse:
  code = result["code"]
  message = (result.get("details") or {}).get("message")
  match code:
    case "VALIDATION_ERROR":
      return JSONResponse({"error": message if message is not None else "Ogiltiga uppgifter för den anställda"}, status_code=400)
    case "EMPLOYEE_SAMMALONEREGELN_DEGREE_CHANGED":
      # The sentence names both ways out; the code rides along for a client that dispatches on it.
      entry = get_error_entry(code)
      return JSONResponse({"error": f"{message}." if message else entry.message_sv if entry else None, "code": code}, status_code=400)
    case "EMPLOYEE_DUPLICATE_PERSONNUMMER":
      return JSONResponse({"error": "En anställd med detta personnummer finns redan"}, status_code=409)
    case "EMPLOYEE_NOT_FOUND":
      return JSONResponse({"error": "Anställd hittades inte"}, status_code=404)
    case _:
      cause = result.get("cause")
      return JSONResponse({"error": get_error_message(cause) if cause else "Något gick fel. Försök igen."}, status_code=500)
