"""The creditor lookup's input and the two lookups' answers (src/lib/operations/bankgiro-lookup.ts, agent.api.17): the
pieces the dashboard routes share with the operations, ported early by banking.api.10. The operations themselves come with
agent.api.17."""

from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.zod import OMIT, ZodModel, ZString, max_len, min_len, trim


class CreditorLookupInputSchema(ZodModel):
  giro: Annotated[
    ZString, trim(), min_len(5), max_len(40), Field(description="The bankgiro or plusgiro number, as typed or stored (digits, spaces and dashes).")
  ]
  type: Annotated[Literal["bankgiro", "plusgiro"], Field(description="Which kind of giro number `giro` is.")]
  ocr: Annotated[
    ZString,
    trim(),
    max_len(40),
    Field(description="The payment's OCR reference, when it has one: the creditor's OCR check runs on it and ocr_valid answers."),
  ] = OMIT
  invoice_ref: Annotated[
    ZString,
    trim(),
    max_len(40),
    Field(description="The payment's free reference (the invoice number) when it has no OCR. Ignored when ocr is given."),
  ] = OMIT


def creditor_lookup_to_output(lookup: Mapping[str, Any]) -> dict[str, Any]:
  """creditorLookupToOutput: the service's answer in the door's shape: flat, so a client that cached the schema keeps
  parsing."""
  closed = {"enabled": lookup["enabled"], "available": False, "reason": None, "creditor_name": None, "ocr_valid": None, "warnings": []}
  if not lookup["enabled"]:
    return closed
  if not lookup["available"]:
    return {**closed, "reason": lookup["reason"]}
  return {**closed, "available": True, "creditor_name": lookup["creditorName"], "ocr_valid": lookup["ocrValid"], "warnings": lookup["warnings"]}


def company_giro_numbers_to_output(lookup: Mapping[str, Any]) -> dict[str, Any]:
  """companyGiroNumbersToOutput."""
  closed = {"enabled": lookup["enabled"], "available": False, "reason": None, "giro_numbers": []}
  if not lookup["enabled"]:
    return closed
  if not lookup["available"]:
    return {**closed, "reason": lookup["reason"]}
  return {**closed, "available": True, "giro_numbers": lookup["giroNumbers"]}
