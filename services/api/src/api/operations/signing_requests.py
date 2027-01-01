"""BankID document signing through the machine doors (src/lib/operations/signing-requests.ts). Only what a created request answers is
here yet: the årsredovisning's signing answers the same. The operations come with agent.api.23."""

from typing import Annotated, Literal

from pydantic import Field

from api.common.zod import ZBool, ZInt, ZodModel, ZString, uuid


class CreatedRequestSignerOutput(ZodModel):
  signer_id: Annotated[ZString, uuid()]
  position: ZInt
  name: ZString
  email: ZString | None
  annual_report_signature_id: Annotated[ZString, uuid()] | None
  lock: Literal["none", "member", "personnummer"]
  email_sent: ZBool
  url: ZString | None = Field(description="The signer's link, only when no mail reached them. The credential itself.")


class SigningRequestCreatedOutput(ZodModel):
  signing_request_id: Annotated[ZString, uuid()]
  status: Literal["open"]
  title: ZString
  document_id: Annotated[ZString, uuid()]
  document_sha256: ZString
  expires_at: ZString
  signers: list[CreatedRequestSignerOutput]
