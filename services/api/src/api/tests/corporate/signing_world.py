"""Shared shapes for the signing tests (port of src/lib/signing/__tests__/fixtures.ts): ids, rows as the server reads them and a real one-page
PDF. Storage is the `bucket` fixture of api.tests.reconciliation.conftest and logs are read with structlog.testing.capture_logs."""

from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast

from api.common.pdf.render import html_to_pdf
from api.signing.types import SigningRequestRow, SigningSignerRow

COMPANY: Final = "33333333-3333-4333-8333-333333333333"
SENDER: Final = "44444444-4444-4444-8444-444444444444"
MEMBER: Final = "55555555-5555-4555-8555-555555555555"
DOC: Final = "66666666-6666-4666-8666-666666666666"
REQ: Final = "77777777-7777-4777-8777-777777777777"
SIGNER: Final = "88888888-8888-4888-8888-888888888888"
VERSION: Final = "99999999-9999-4999-8999-999999999999"
# A valid personnummer (Luhn), 12 digits as TIC answers it.
PN: Final = "199001011239"
BANKID_TEST_KEY: Final = "a" * 64
BASE_URL: Final = "https://app.fortknox.example"


def one_page_pdf(text: str = "Hyresavtal") -> bytes:
  """An A4 page with one line of text."""
  return html_to_pdf(f"<style>@page {{ size: A4; margin: 56pt }}</style><p style='font-size: 14pt'>{text}</p>")


def _iso(offset: timedelta) -> str:
  return (datetime.now(UTC) + offset).isoformat()


def request_row(**overrides: Any) -> SigningRequestRow:
  row: SigningRequestRow = {
    "id": REQ,
    "company_id": COMPANY,
    "created_by": SENDER,
    "created_via": "app",
    "document_id": DOC,
    "document_sha256": "ab" * 32,
    "title": "Hyresavtal",
    "message": None,
    "annual_report_version_id": None,
    "status": "open",
    "expires_at": _iso(timedelta(days=14)),
    "completed_at": None,
    "declined_at": None,
    "cancelled_at": None,
    "signed_document_id": None,
    "evidence_document_id": None,
    "created_at": _iso(timedelta(hours=-1)),
  }
  return cast(SigningRequestRow, {**row, **overrides})


def signer_row(**overrides: Any) -> SigningSignerRow:
  row: SigningSignerRow = {
    "id": SIGNER,
    "company_id": COMPANY,
    "signing_request_id": REQ,
    "position": 1,
    "name": "Anna Andersson",
    "email": "anna@example.se",
    "role_label": None,
    "user_id": None,
    "lock_kind": "none",
    "annual_report_signature_id": None,
    "link_sent_at": None,
    "last_reminded_at": None,
    "status": "pending",
    "bankid_session_id": None,
    "bankid_session_started_at": None,
    "signed_at": None,
    "bankid_given_name": None,
    "bankid_surname": None,
    "declined_at": None,
    "decline_reason": None,
    "last_error_code": None,
    "created_at": _iso(timedelta(hours=-1)),
  }
  return cast(SigningSignerRow, {**row, **overrides})
