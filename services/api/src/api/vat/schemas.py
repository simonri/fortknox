"""Response shapes of the VAT module."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints

type RutaKey = Annotated[str, StringConstraints(pattern=r"^ruta[0-9]{2}$")]


class VatFilingChangeVoucher(BaseModel):
  """One verifikat behind a change to a filed period."""

  journal_entry_id: UUID
  voucher: str = Field(description="Series and number, e.g. A60.")
  entry_date: str
  changed_at: str = Field(description="When it was posted, or when the rättelse was made.")
  kind: Literal["posted", "rattelse", "redated"] = Field(
    description="posted: a verifikat posted after the filing; rattelse: lines corrected inline; redated: moved across the period boundary."
  )
  rutor_change: dict[RutaKey, float]


class VatFilingChange(BaseModel):
  """What changed a filed momsdeklaration after it was filed (VatFilingChangeSchema): api.vat.filed_period_changes' answer
  as every door that lists filings puts it on the wire."""

  changed_after: str = Field(description="Changes count from this instant: the end of the filed day, or the end of a later history import.")
  rutor_change: dict[RutaKey, float] = Field(description="Per ruta, the change since the filing, signed as filed (ruta49 positive = more moms att betala).")
  verifikat: list[VatFilingChangeVoucher] = Field(description="The verifikat behind the change, oldest first.")
