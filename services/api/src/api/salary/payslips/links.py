"""Secure payslip links: the token lifecycle for emailed payslip URLs (port of src/lib/salary/payslips/links.ts,
ported early by salary.api.01).

Payslips are delivered as links, never attachments. The token IS the authentication for the public /payslip/{token}
surface, so it is a credential: 32 random bytes, sha256-hashed at rest, one live link per (salary_run, employee),
rotated on every resend and revoked when the run is corrected.
"""

import base64
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.salary.rows import attempt, db_message, json_row

PAYSLIP_LINK_TTL_DAYS = 90

# 32 bytes base64url = 43 chars, alphabet [A-Za-z0-9_-].
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def _iso(dt: datetime) -> str:
  return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def generate_payslip_token() -> tuple[str, str]:
  token = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
  return token, hash_payslip_token(token)


def hash_payslip_token(token: str) -> str:
  return hashlib.sha256(token.encode()).hexdigest()


def is_valid_payslip_token_format(token: str) -> bool:
  return _TOKEN_RE.fullmatch(token) is not None


class PayslipLinkError(Exception):
  pass


async def rotate_link_for_employee(session: AsyncSession, *, company_id: Any, salary_run_id: Any, employee_id: Any, user_id: Any) -> str:
  """Create or rotate the link for one employee in a run (overwriting token_hash, so an earlier link stops
  resolving). Returns the RAW token, which is never persisted."""
  token, token_hash = generate_payslip_token()
  expires_at = _iso(datetime.now(UTC) + timedelta(days=PAYSLIP_LINK_TTL_DAYS))
  written = await attempt(
    session,
    """
      INSERT INTO salary_payslip_links (company_id, salary_run_id, employee_id, user_id, token_hash, expires_at, revoked_at)
      VALUES (CAST(CAST(:c AS text) AS uuid), CAST(CAST(:r AS text) AS uuid), CAST(CAST(:e AS text) AS uuid), CAST(CAST(:u AS text) AS uuid),
              :h, CAST(CAST(:x AS text) AS timestamptz), NULL)
      ON CONFLICT (salary_run_id, employee_id) DO UPDATE SET company_id = EXCLUDED.company_id, user_id = EXCLUDED.user_id,
        token_hash = EXCLUDED.token_hash, expires_at = EXCLUDED.expires_at, revoked_at = NULL
    """,
    {"c": str(company_id), "r": str(salary_run_id), "e": str(employee_id), "u": str(user_id), "h": token_hash, "x": expires_at},
  )
  if written.error is not None:
    raise PayslipLinkError(f"Kunde inte skapa lönebeskedslänk: {db_message(written.error)}")
  return token


async def revoke_links_for_run(session: AsyncSession, salary_run_id: Any) -> None:
  """Revoke every live link for a run (the run was corrected: the storno replaces the payslips). Unchecked, as in
  the TS."""
  await attempt(
    session,
    "UPDATE salary_payslip_links SET revoked_at = CAST(CAST(:now AS text) AS timestamptz) WHERE salary_run_id::text = CAST(:r AS text) AND revoked_at IS NULL",
    {"now": _iso(datetime.now(UTC)), "r": str(salary_run_id)},
  )


@dataclass(frozen=True, slots=True)
class ResolvedPayslipToken:
  ok: bool
  link: dict[str, Any] | None = None
  reason: str | None = None


async def resolve_payslip_token(session: AsyncSession, token: str) -> ResolvedPayslipToken:
  """Resolve a raw token from the public surface (no company context: code is the only guard): strict hash
  equality, then revocation and expiry. Touches the access tracking on success. Never log the raw token."""
  if not is_valid_payslip_token_format(token):
    return ResolvedPayslipToken(ok=False, reason="invalid_format")
  found = await attempt(
    session,
    "SELECT id, company_id, salary_run_id, employee_id, token_hash, expires_at, revoked_at, access_count FROM salary_payslip_links WHERE token_hash = :h",
    {"h": hash_payslip_token(token)},
  )
  # maybeSingle(): an error or more than one row is no data.
  if found.error is not None or len(found.rows) != 1:
    return ResolvedPayslipToken(ok=False, reason="not_found")
  link = json_row(found.rows[0])
  if link["revoked_at"]:
    return ResolvedPayslipToken(ok=False, reason="revoked")
  expires = found.rows[0]["expires_at"]
  if expires < datetime.now(UTC):
    return ResolvedPayslipToken(ok=False, reason="expired")
  await attempt(
    session,
    "UPDATE salary_payslip_links SET last_accessed_at = CAST(CAST(:now AS text) AS timestamptz), access_count = :n WHERE id = :id",
    {"now": _iso(datetime.now(UTC)), "n": (link["access_count"] or 0) + 1, "id": found.rows[0]["id"]},
  )
  return ResolvedPayslipToken(ok=True, link=link)
