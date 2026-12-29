"""Shapes and limits of BankID document signing (port of src/lib/signing/types.ts, ported early by corporate.api.01). A signing
request is one archived PDF, frozen by its SHA-256, and the people who should sign it; every write is the server's."""

import time
from datetime import datetime
from typing import Any, Final, Literal, TypedDict

SIGNING_DEFAULT_TTL_DAYS: Final = 14
SIGNING_MAX_TTL_DAYS: Final = 90
# A document sent for signing has at most this many signers.
SIGNING_MAX_SIGNERS: Final = 5
# An årsredovisning is signed by the board, the VD and the auditor: its signer slots have their own cap.
SIGNING_MAX_ANNUAL_REPORT_SIGNERS: Final = 20
SIGNING_TITLE_MAX: Final = 200
SIGNING_MESSAGE_MAX: Final = 1000
SIGNING_NAME_MAX: Final = 200
SIGNING_ROLE_MAX: Final = 100
SIGNING_DECLINE_REASON_MAX: Final = 500
# The largest PDF that can be sent for signing (the signer's page loads it whole).
SIGNING_MAX_DOCUMENT_BYTES: Final = 10 * 1024 * 1024
# A signer is reminded at most this often.
SIGNING_REMIND_INTERVAL_MS: Final = 24 * 60 * 60 * 1000

type SigningRequestStatus = Literal["open", "completed", "declined", "cancelled"]
# What a reader sees: an open request past its expiry reads as expired.
type SigningRequestState = Literal["open", "completed", "declined", "cancelled", "expired"]
type SignerStatus = Literal["pending", "signed", "declined"]
type SignerLockKind = Literal["none", "member", "personnummer"]
type SigningCreatedVia = Literal["app", "api", "mcp"]


class SigningRequestRow(TypedDict):
  id: str
  company_id: str
  created_by: str
  created_via: SigningCreatedVia
  document_id: str
  document_sha256: str
  title: str
  message: str | None
  annual_report_version_id: str | None
  status: SigningRequestStatus
  expires_at: str
  completed_at: str | None
  declined_at: str | None
  cancelled_at: str | None
  signed_document_id: str | None
  evidence_document_id: str | None
  created_at: str


class SigningSignerRow(TypedDict):
  """A signer as the server reads it; never token_hash."""

  id: str
  company_id: str
  signing_request_id: str
  position: int
  name: str
  email: str | None
  role_label: str | None
  user_id: str | None
  lock_kind: SignerLockKind
  annual_report_signature_id: str | None
  link_sent_at: str | None
  last_reminded_at: str | None
  status: SignerStatus
  bankid_session_id: str | None
  bankid_session_started_at: str | None
  signed_at: str | None
  bankid_given_name: str | None
  bankid_surname: str | None
  declined_at: str | None
  decline_reason: str | None
  last_error_code: str | None
  created_at: str


def request_state(request: SigningRequestRow | dict[str, Any], now: float | None = None) -> SigningRequestState:
  """The request's state as a reader sees it at `now` (epoch milliseconds)."""
  at = time.time() * 1000 if now is None else now
  if request["status"] == "open" and datetime.fromisoformat(request["expires_at"]).timestamp() * 1000 <= at:
    return "expired"
  state: SigningRequestState = request["status"]
  return state
