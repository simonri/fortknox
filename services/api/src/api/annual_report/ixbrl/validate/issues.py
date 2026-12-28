"""What a preflight rule reports (PreflightIssue of src/lib/bokslut/ixbrl/validate/rules.ts)."""

from typing import Literal, TypedDict


class PreflightIssue(TypedDict):
  # Bolagsverket's kontrollera code where one exists, else our own ACC-xxx.
  code: str
  severity: Literal["error", "warn"]
  message: str


def error(code: str, message: str) -> PreflightIssue:
  return {"code": code, "severity": "error", "message": message}


def warn(code: str, message: str) -> PreflightIssue:
  return {"code": code, "severity": "warn", "message": message}
