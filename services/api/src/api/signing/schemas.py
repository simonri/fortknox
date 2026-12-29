"""Request bodies and queries of the signing routes."""

from typing import Annotated

from pydantic import AfterValidator, ConfigDict

from api.common.zod import OMIT, ZBool, ZInt, ZodModel, ZString, gte, lte, max_len, min_len, regex, trim, uuid
from api.common.zod import email as email_format
from api.signing.types import (
  SIGNING_DECLINE_REASON_MAX,
  SIGNING_MAX_SIGNERS,
  SIGNING_MAX_TTL_DAYS,
  SIGNING_MESSAGE_MAX,
  SIGNING_NAME_MAX,
  SIGNING_ROLE_MAX,
  SIGNING_TITLE_MAX,
  SigningRequestStatus,
)


class _StrictBody(ZodModel):
  """z.object(...).strict()."""

  model_config = ConfigDict(extra="forbid")


type _Uuid = Annotated[ZString, uuid()]


class SigningRequestListQuery(ZodModel):
  document_id: _Uuid = OMIT
  annual_report_version_id: _Uuid = OMIT
  status: SigningRequestStatus = OMIT


class SigningRequestSignerBody(_StrictBody):
  name: Annotated[ZString, trim(), min_len(1), max_len(SIGNING_NAME_MAX)]
  email: Annotated[ZString, trim(), email_format(), max_len(254)] | None = None
  role_label: Annotated[ZString, trim(), max_len(SIGNING_ROLE_MAX)] | None = None
  user_id: _Uuid | None = None
  # The app's dialog only: locks the signer to this person. Never on the v1 or MCP doors.
  personal_number: Annotated[ZString, max_len(20)] | None = None


class SigningRequestCreateBody(_StrictBody):
  document_id: _Uuid
  title: Annotated[ZString, trim(), min_len(1), max_len(SIGNING_TITLE_MAX)]
  message: Annotated[ZString, max_len(SIGNING_MESSAGE_MAX)] | None = None
  expires_in_days: Annotated[ZInt, gte(1), lte(SIGNING_MAX_TTL_DAYS)] | None = None
  send_email: ZBool = OMIT
  signers: Annotated[list[SigningRequestSignerBody], min_len(1), max_len(SIGNING_MAX_SIGNERS)]


class SigningDeclineBody(_StrictBody):
  reason: Annotated[ZString, max_len(SIGNING_DECLINE_REASON_MAX)] | None = None


class VerifyBody(_StrictBody):
  sha256: Annotated[ZString, trim(), AfterValidator(str.lower), regex(r"^[0-9a-f]{64}$")]
