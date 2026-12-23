"""What a filed declaration asks to have on the skattekonto (src/lib/payments/orders/skattekonto-sources.ts,
banking.api.16).

Ported early by banking.api.10: how a caller names what a skattekonto payment pays, the same on every door (the dashboard
route and payment-orders.prepare): SkattekontoSourceFields (SKATTEKONTO_SOURCE_FIELDS with refineSkattekontoSource) and
toSkattekontoSource. The resolvers that read the declarations come with banking.api.16.
"""

from typing import Annotated, Any, Literal

from pydantic import Field

from api.common.api_schemas._shared import SaneIsoDate, Uuid
from api.common.zod import OMIT, RefineCtx, ZInt, ZodModel, gte, lte, zod_refine

_DECLARATION_FIELDS = ("period_type", "year", "period", "month", "fiscal_period_id")
"""The fields that name one declaration."""


class SkattekontoSourceFields(ZodModel):
  """next_charge (the default) is what the synced skattekonto lacks for its next charge; vat_declaration and agi name a
  declaration by its period; due_date names a day and pays every declaration due on it."""

  source: Annotated[
    Literal["next_charge", "vat_declaration", "agi", "due_date"],
    Field(
      description=(
        "What the payment pays. next_charge (default): what the synced skattekonto lacks for its next charge. vat_declaration: "
        + "the momsdeklaration of period_type/year/period (ruta 49, due on its deadline). agi: the arbetsgivardeklaration of "
        + "year/month (avdragen skatt + arbetsgivaravgifter, due the 12th, 17th in January and August). due_date: everything "
        + "declared due on due_date (the momsdeklaration and the AGI due that day) as one payment."
      )
    ),
  ] = OMIT
  period_type: Annotated[Literal["monthly", "quarterly", "yearly"], Field(description="vat_declaration: the momsperiod length.")] = OMIT
  year: Annotated[
    ZInt,
    gte(2000),
    lte(2100),
    Field(description="vat_declaration and agi: calendar year of the period; for yearly VAT, the year the räkenskapsår ends."),
  ] = OMIT
  period: Annotated[ZInt, gte(1), lte(12), Field(description="vat_declaration: 1-12 monthly, 1-4 quarterly, 1 yearly.")] = OMIT
  month: Annotated[ZInt, gte(1), lte(12), Field(description="agi: the redovisningsperiod, the month the pay went out (1-12).")] = OMIT
  fiscal_period_id: Annotated[
    Uuid, Field(description="vat_declaration, yearly only: the räkenskapsår whose bounds the period takes, for a broken fiscal year.")
  ] = OMIT
  due_date: Annotated[SaneIsoDate, Field(description="due_date: YYYY-MM-DD, the day the declarations must be paid by (e.g. 2026-11-12).")] = OMIT

  @zod_refine
  def _refine_skattekonto_source(self) -> "SkattekontoSourceFields":
    """refineSkattekontoSource: each source's required fields, and no declaration fields without one."""
    ctx = RefineCtx()
    given = [field for field in _DECLARATION_FIELDS if getattr(self, field) is not None]
    if self.source != "due_date" and self.due_date is not None:
      ctx.add("due_date is for source due_date only.", ["due_date"])
    if self.source == "due_date":
      if self.due_date is None:
        ctx.add("due_date needs due_date.", ["due_date"])
      for field in given:
        ctx.add("due_date pays every declaration due that day: name no period.", [field])
    elif self.source == "vat_declaration":
      for field in ("period_type", "year", "period"):
        if field not in given:
          ctx.add(f"vat_declaration needs {field}.", [field])
      if self.period_type == "quarterly" and self.period is not None and self.period > 4:
        ctx.add("For quarterly period_type, period must be 1-4.", ["period"])
      if self.period_type == "yearly" and self.period is not None and self.period != 1:
        ctx.add("For yearly period_type, period must be 1.", ["period"])
      if self.fiscal_period_id and self.period_type != "yearly":
        ctx.add("fiscal_period_id is for a yearly period only.", ["fiscal_period_id"])
    elif self.source == "agi":
      for field in ("year", "month"):
        if field not in given:
          ctx.add(f"agi needs {field}.", [field])
    else:
      for field in given:
        ctx.add("Name source vat_declaration or agi to pay a declaration.", [field])
    ctx.done()
    return self


def to_skattekonto_source(value: SkattekontoSourceFields) -> dict[str, Any] | None:
  """toSkattekontoSource: the validated fields as a source; None for the next charge."""
  if value.source == "vat_declaration" and value.period_type and value.year is not None and value.period is not None:
    return {
      "kind": "vat_declaration",
      "periodType": value.period_type,
      "year": value.year,
      "period": value.period,
      "fiscalPeriodId": value.fiscal_period_id,
    }
  if value.source == "agi" and value.year is not None and value.month is not None:
    return {"kind": "agi", "year": value.year, "month": value.month}
  if value.source == "due_date" and value.due_date is not None:
    return {"kind": "due_date", "dueDate": value.due_date}
  return None
