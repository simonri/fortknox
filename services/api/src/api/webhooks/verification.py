"""Webhook endpoint ownership verification, ADA CASA 7.1.2 (port of src/lib/webhooks/verification.ts, ported early by
events.api.01).

Before deliveries go to a URL, the URL proves that whoever runs it wants them: a challenge-response handshake.

Request: a POST to the webhook_url, signed exactly like a delivery (X-Gnubok-Signature with the webhook's own
secret), X-Gnubok-Event: webhook.verification, and the standard envelope with
`data.object = {"webhook_id": ..., "challenge": "<random>"}`. Expected answer within 10 s, no redirects: any 2xx with
the JSON body `{"challenge": "<the same value>"}` at the top level (at most 4 KB). The challenge sits inside
data.object but must come back at the top level, so an echo service cannot pass without the owner writing a handler.

The handshake is synchronous (challenge generated, sent and compared in one call, never stored); the webhooks row
records only the outcome, and the webhooks_verification_guard trigger resets it whenever webhook_url changes.

Attempted by POST /webhooks/{id}/verify (manual, `verify_webhook_now`) and the per-minute dispatch cron
(`run_due_verifications`): new and changed URLs after 1m, 5m, 30m, 2h, 12h, then daily, 8 attempts in all;
endpoints in the legacy grace window daily until it closes.

Delivery gate: events are enqueued and dispatched only while the endpoint is verified, or unverified inside its grace
window.
"""

import asyncio
import hashlib
import hmac
import math
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.actor_context import CommitActor
from api.common.js_json import js_stringify, json_parse
from api.common.logger import create_logger
from api.common.zod import ZInt, ZodModel, ZString
from api.webhooks import pinned_fetch as pinned_fetch_module
from api.webhooks.pinned_fetch import PinnedFetch, PinnedFetchInit, PinnedFetchResult
from api.webhooks.signing import sign_payload

log = create_logger("webhooks/verification")

VERIFICATION_EVENT_TYPE = "webhook.verification"

REQUEST_TIMEOUT_MS = 10_000
MAX_RESPONSE_BODY_BYTES = 4096

VERIFICATION_BACKOFF_SECONDS: tuple[int, ...] = (
  60,  # 1m
  5 * 60,  # 5m
  30 * 60,  # 30m
  2 * 60 * 60,  # 2h
  12 * 60 * 60,  # 12h
  24 * 60 * 60,  # then daily
)
"""Delay before automatic attempt n+1, indexed by n-1; the last entry repeats."""

MAX_AUTOMATIC_ATTEMPTS = 8
"""Automatic attempts for an endpoint outside a grace window (about 2.6 days on the schedule above). Inside the window
attempts continue daily."""

MANUAL_VERIFY_COOLDOWN_SECONDS = 10
"""A manual attempt within this many seconds of the previous one is refused."""

SWEEP_LIMIT = 5
"""Handshakes the cron runs per tick, in parallel."""

SWEEP_LEASE_SECONDS = 5 * 60
"""How long a cron claim holds a row before another tick may retry it."""

WEBHOOK_VERIFICATION_COLUMNS = (
  "verified_at, verification_grace_ends_at, verification_attempts, verification_last_attempt_at, verification_last_error, verification_next_attempt_at"
)
"""Verification columns every webhook read surface returns."""

WEBHOOK_VERIFICATION_STATUSES = ("verified", "pending", "grace_period", "paused")

type WebhookVerificationStatus = Literal["verified", "pending", "grace_period", "paused"]


class WebhookVerificationResponseFields(ZodModel):
  """WEBHOOK_VERIFICATION_RESPONSE_FIELDS: the fields every v1 webhook read carries (list, detail, create, update,
  verify), one shape so the OpenAPI spec and the generated skill describe the state the same way on every endpoint.

  The v1 webhook response models inherit it as a mixin, as the TS routes spread the zod fields into their z.object.
  The timestamps are wire strings (ISO 8601, as the row serializer writes them), never datetimes."""

  verification_status: WebhookVerificationStatus
  verified_at: ZString | None
  verification_grace_ends_at: ZString | None
  verification_attempts: ZInt
  verification_last_attempt_at: ZString | None
  verification_last_error: ZString | None
  verification_next_attempt_at: ZString | None


def _floor_ms(value: datetime) -> datetime:
  """Truncate to whole milliseconds, the precision of a JS Date (and of `new Date(str)` reading a stored value)."""
  return value.replace(microsecond=(value.microsecond // 1000) * 1000)


def _now() -> datetime:
  """`new Date()`: millisecond precision, so every timestamp written holds the same instant its toISOString() names."""
  return _floor_ms(datetime.now(UTC))


def _as_datetime(value: datetime | str | None) -> datetime | None:
  """`new Date(value)`: whole milliseconds, so comparisons run on the grid TS's getTime() uses."""
  if value is None:
    return None
  return _floor_ms(value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00")))


def iso(value: datetime) -> str:
  """Date.prototype.toISOString."""
  utc = value.astimezone(UTC)
  return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def _field(webhook: Any, name: str) -> Any:
  return webhook.get(name) if isinstance(webhook, dict) else getattr(webhook, name)


def webhook_verification_status(webhook: Any, now: datetime | None = None) -> WebhookVerificationStatus:
  """verified: the current URL passed the handshake. pending: a new or changed URL that has not passed; nothing is
  delivered. grace_period: an endpoint that predates verification, still receiving events until its window ends.
  paused: the same after its window closed; nothing is delivered until it passes.

  `webhook` is anything with `verified_at` and `verification_grace_ends_at` (a row mapping or an object)."""
  now = now or _now()
  if _field(webhook, "verified_at"):
    return "verified"
  grace = _as_datetime(_field(webhook, "verification_grace_ends_at"))
  if not grace:
    return "pending"
  return "grace_period" if grace > now else "paused"


def verification_allows_delivery(webhook: Any, now: datetime | None = None) -> bool:
  """True when events may be enqueued for and delivered to this endpoint."""
  return webhook_verification_status(webhook, now) in ("verified", "grace_period")


def with_verification_status(row: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
  """A webhook row as the API returns it: the stored columns plus the derived status."""
  return {**row, "verification_status": webhook_verification_status(row, now)}


def next_automatic_attempt_at(attempts: int, now: datetime, grace_ends_at: datetime | str | None) -> datetime | None:
  """When the cron should try again after a failed attempt, or None when automatic attempts stop (the owner then calls
  POST /webhooks/{id}/verify)."""
  grace = _as_datetime(grace_ends_at)
  grace_active = grace is not None and grace > now
  if not grace_active and attempts >= MAX_AUTOMATIC_ATTEMPTS:
    return None
  index = min(max(attempts, 1) - 1, len(VERIFICATION_BACKOFF_SECONDS) - 1)
  return now + timedelta(seconds=VERIFICATION_BACKOFF_SECONDS[index])


def generate_challenge() -> str:
  """256 bits from the CSPRNG, URL-safe: 43 characters."""
  return secrets.token_urlsafe(32)


@dataclass(frozen=True, slots=True)
class VerificationRequest:
  body: str
  headers: dict[str, str]


def build_verification_request(*, webhook_id: str, api_version: str, secret: str, challenge: str, attempt_id: str, now: datetime) -> VerificationRequest:
  created = int(now.timestamp())
  body = js_stringify(
    {
      "id": attempt_id,
      "type": VERIFICATION_EVENT_TYPE,
      "api_version": api_version,
      "created": created,
      "data": {"object": {"webhook_id": webhook_id, "challenge": challenge}},
      "previous_attributes": None,
    }
  )
  signed = sign_payload(body=body, secret=secret, timestamp=created)
  return VerificationRequest(
    body=body,
    headers={
      "Content-Type": "application/json",
      "X-Gnubok-Signature": signed.header,
      "X-Gnubok-Event": VERIFICATION_EVENT_TYPE,
      "X-Gnubok-Delivery": attempt_id,
      "X-Gnubok-Api-Version": api_version,
      "X-Request-Id": f"whver_{attempt_id}",
      "User-Agent": "gnubok-webhook/1",
    },
  )


@dataclass(frozen=True, slots=True)
class VerdictOk:
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class VerdictFailed:
  reason: str
  detail: str | None = None
  ok: Literal[False] = False


type VerificationVerdict = VerdictOk | VerdictFailed


def _challenges_match(received: str, expected: str) -> bool:
  # Both sides hashed to equal-length digests, so the comparison is constant-time whatever length came back.
  a = hashlib.sha256(received.encode("utf-8", "surrogatepass")).digest()
  b = hashlib.sha256(expected.encode("utf-8")).digest()
  return hmac.compare_digest(a, b)


def evaluate_verification_response(result: PinnedFetchResult, challenge: str) -> VerificationVerdict:
  """Whether one handshake response proves ownership. Pure."""
  match result.kind:
    case "unsafe_url":
      return VerdictFailed(f"url_unsafe:{result.reason}", result.detail)  # type: ignore[union-attr]
    case "redirect_blocked":
      return VerdictFailed("redirect_blocked", f"HTTP {result.status}")  # type: ignore[union-attr]
    case "timeout":
      return VerdictFailed("timeout")
    case "transport_error":
      return VerdictFailed("transport_error", result.detail)
    case _:
      status: int = result.status  # type: ignore[union-attr]
      if status < 200 or status >= 300:
        return VerdictFailed(f"http_{status}")
      if result.body_truncated:  # type: ignore[union-attr]
        return VerdictFailed("response_too_large")
      try:
        parsed = json_parse(result.body)  # type: ignore[union-attr]
      except ValueError:
        return VerdictFailed("response_not_json")
      echoed = parsed.get("challenge") if isinstance(parsed, dict) else None
      if not isinstance(echoed, str):
        return VerdictFailed("challenge_missing")
      if not _challenges_match(echoed, challenge):
        return VerdictFailed("challenge_mismatch")
      return VerdictOk()


def _format_failure(verdict: VerdictFailed) -> str:
  message = f"{verdict.reason}: {verdict.detail}" if verdict.detail else verdict.reason
  return f"{message[:297]}..." if len(message) > 300 else message


@dataclass(frozen=True, slots=True)
class VerifiableWebhook:
  id: UUID
  company_id: UUID
  webhook_url: str
  secret: str
  api_version_pinned: str
  verification_attempts: int
  verification_grace_ends_at: datetime | None


@dataclass(frozen=True, slots=True)
class CronActor:
  kind: Literal["cron"] = "cron"


@dataclass(frozen=True, slots=True)
class ApiKeyActor:
  """A key's `credential` is what credentialActor (src/lib/auth/api-keys.ts, not ported yet: FOLLOWUPS events.delta.02)
  answers for it, the same name it signs every other record with."""

  user_id: UUID
  api_key_id: UUID | None
  credential: CommitActor
  kind: Literal["api_key"] = "api_key"


type VerificationActor = CronActor | ApiKeyActor


@dataclass(frozen=True, slots=True)
class OutcomeVerified:
  verified_at: datetime
  kind: Literal["verified"] = "verified"


@dataclass(frozen=True, slots=True)
class OutcomeFailed:
  reason: str
  error: str
  next_attempt_at: datetime | None
  kind: Literal["failed"] = "failed"


@dataclass(frozen=True, slots=True)
class OutcomeSuperseded:
  """The URL changed or another attempt verified it meanwhile: nothing recorded."""

  kind: Literal["superseded"] = "superseded"


type VerificationOutcome = OutcomeVerified | OutcomeFailed | OutcomeSuperseded


async def _handshake(webhook: VerifiableWebhook, now: datetime, pinned_fetch_impl: PinnedFetch | None) -> VerificationVerdict:
  fetch = pinned_fetch_impl or pinned_fetch_module.pinned_https_fetch
  challenge = generate_challenge()
  attempt_id = str(uuid.uuid4())
  request = build_verification_request(
    webhook_id=str(webhook.id),
    api_version=webhook.api_version_pinned,
    secret=webhook.secret,
    challenge=challenge,
    attempt_id=attempt_id,
    now=now,
  )
  # The same DNS-rebinding-safe, redirect-refusing, SSRF-guarded transport as every delivery: the handshake is itself a
  # request to a URL nobody has vouched for yet.
  result = await fetch(
    webhook.webhook_url,
    PinnedFetchInit(method="POST", headers=request.headers, body=request.body, timeout_ms=REQUEST_TIMEOUT_MS, max_response_bytes=MAX_RESPONSE_BODY_BYTES),
  )
  return evaluate_verification_response(result, challenge)


_CONDITIONAL = "WHERE id = :id AND company_id = :company_id AND webhook_url = :webhook_url AND verified_at IS NULL RETURNING id"


async def _record(
  session: AsyncSession, webhook: VerifiableWebhook, actor: VerificationActor, now: datetime, verdict: VerificationVerdict
) -> VerificationOutcome:
  """Both writes are conditional on the URL still being the one contacted and the row still being unverified: an
  answer from a URL the owner has since replaced must never verify the replacement."""
  attempts = webhook.verification_attempts + 1
  log_ctx = {"webhookId": str(webhook.id), "companyId": str(webhook.company_id), "attempt": attempts, "actor": actor.kind}
  keys = {"id": webhook.id, "company_id": webhook.company_id, "webhook_url": webhook.webhook_url}

  if isinstance(verdict, VerdictOk):
    rows = (
      await session.execute(
        text(
          "UPDATE webhooks SET verified_at = :now, verification_attempts = :attempts, verification_last_attempt_at = :now, "  # noqa: ISC002
          "verification_last_error = NULL, verification_next_attempt_at = NULL " + _CONDITIONAL
        ),
        {**keys, "now": now, "attempts": attempts},
      )
    ).all()
    if not rows:
      log.info("verification passed but superseded", log_ctx)
      return OutcomeSuperseded()
    log.info("webhook endpoint verified", log_ctx)
    await _write_verified_audit(session, webhook, actor, now)
    return OutcomeVerified(verified_at=now)

  error = _format_failure(verdict)
  next_attempt_at = next_automatic_attempt_at(attempts, now, webhook.verification_grace_ends_at)
  rows = (
    await session.execute(
      text(
        "UPDATE webhooks SET verification_attempts = :attempts, verification_last_attempt_at = :now, "  # noqa: ISC002
        "verification_last_error = :error, verification_next_attempt_at = :next " + _CONDITIONAL
      ),
      {**keys, "now": now, "attempts": attempts, "error": error, "next": next_attempt_at},
    )
  ).all()
  if not rows:
    return OutcomeSuperseded()
  log.info("webhook verification failed", {**log_ctx, "reason": verdict.reason})
  return OutcomeFailed(reason=verdict.reason, error=error, next_attempt_at=next_attempt_at)


async def attempt_webhook_verification(
  session: AsyncSession,
  webhook: VerifiableWebhook,
  actor: VerificationActor,
  *,
  now: datetime | None = None,
  pinned_fetch_impl: PinnedFetch | None = None,
) -> VerificationOutcome:
  """Run one handshake against the webhook's current URL and record the result."""
  now = _floor_ms(now) if now is not None else _now()
  verdict = await _handshake(webhook, now, pinned_fetch_impl)
  return await _record(session, webhook, actor, now, verdict)


async def _write_verified_audit(session: AsyncSession, webhook: VerifiableWebhook, actor: VerificationActor, verified_at: datetime) -> None:
  """Audit trail for the moment a URL became eligible for deliveries (V16 / A.8.15). A failed audit write never undoes
  the verification; it is logged at error level so the gap is alertable."""
  is_key = isinstance(actor, ApiKeyActor)
  try:
    async with session.begin_nested():
      await session.execute(
        text(
          "INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, actor_id, actor_type, actor_label, description, new_state) "  # noqa: ISC002
          "VALUES (:user_id, :company_id, 'UPDATE', 'webhooks', :record_id, :actor_id, :actor_type, :actor_label, :description, CAST(:new_state AS jsonb))"
        ),
        {
          "user_id": actor.user_id if is_key else None,  # type: ignore[union-attr]
          "company_id": webhook.company_id,
          "record_id": webhook.id,
          "actor_id": actor.api_key_id if is_key else None,  # type: ignore[union-attr]
          "actor_type": actor.credential.type if is_key else "cron",  # type: ignore[union-attr]
          "actor_label": actor.credential.label if is_key else "webhook-verification",  # type: ignore[union-attr]
          "description": f"Webhook endpoint verified by challenge-response: {webhook.webhook_url}",
          "new_state": js_stringify({"webhook_url": webhook.webhook_url, "verified_at": iso(verified_at)}),
        },
      )
  except Exception as e:
    log.error(  # noqa: TRY400 (create_logger, not logging)
      "audit_log insert failed for webhook verification",
      Exception(str(e) or "audit_log insert failed"),
      {"webhookId": str(webhook.id), "companyId": str(webhook.company_id), "code": getattr(getattr(e, "orig", None), "sqlstate", None)},
    )


@dataclass(slots=True)
class VerificationSweepSummary:
  picked: int = 0
  verified: int = 0
  failed: int = 0
  skipped: int = 0
  """Due but claimed by a concurrent run, or superseded mid-attempt."""

  def to_dict(self) -> dict[str, int]:
    return {"picked": self.picked, "verified": self.verified, "failed": self.failed, "skipped": self.skipped}


_VERIFIABLE = "id, company_id, webhook_url, secret, api_version_pinned, verification_attempts, verification_grace_ends_at"


def _verifiable(row: Any) -> VerifiableWebhook:
  m = row._mapping
  return VerifiableWebhook(**{k: m[k] for k in VerifiableWebhook.__dataclass_fields__})


async def run_due_verifications(
  session: AsyncSession,
  *,
  now: datetime | None = None,
  limit: int | None = None,
  pinned_fetch_impl: PinnedFetch | None = None,
) -> VerificationSweepSummary:
  """The cron half: attempt every due handshake (up to SWEEP_LIMIT per tick, in parallel, so one slow endpoint costs
  one timeout). Each row is first claimed with a conditional UPDATE moving verification_next_attempt_at onto a lease,
  so an overlapping tick cannot contact the same URL twice; a run that dies mid-attempt leaves a lease that expires.

  The claims are committed before any request goes out. The handshakes run in parallel; their results are recorded one
  after another on `session` (an AsyncSession is not concurrency-safe), each committed."""
  now = _floor_ms(now) if now is not None else _now()
  summary = VerificationSweepSummary()

  try:
    async with session.begin_nested():
      due = [
        _verifiable(row)
        for row in (
          await session.execute(
            text(
              f"SELECT {_VERIFIABLE} FROM webhooks WHERE verified_at IS NULL AND verification_next_attempt_at <= :now "  # noqa: ISC002
              "AND active = true AND disabled_at IS NULL ORDER BY verification_next_attempt_at ASC LIMIT :limit"
            ),
            {"now": now, "limit": limit if limit is not None else SWEEP_LIMIT},
          )
        ).all()
      ]
  except Exception as e:
    log.warn("due verification lookup failed", {"code": getattr(getattr(e, "orig", None), "sqlstate", None)})
    return summary
  summary.picked = len(due)
  if not due:
    return summary

  lease = now + timedelta(seconds=SWEEP_LEASE_SECONDS)
  claimed: list[VerifiableWebhook] = []
  for webhook in due:
    try:
      async with session.begin_nested():
        claim = (
          await session.execute(
            text(
              "UPDATE webhooks SET verification_next_attempt_at = :lease, verification_last_attempt_at = :now "  # noqa: ISC002
              "WHERE id = :id AND verified_at IS NULL AND verification_next_attempt_at <= :now RETURNING id"
            ),
            {"lease": lease, "now": now, "id": webhook.id},
          )
        ).all()
    except Exception:
      claim = []
    if not claim:
      summary.skipped += 1
      continue
    claimed.append(webhook)
  await session.commit()

  verdicts = await asyncio.gather(*(_handshake(w, now, pinned_fetch_impl) for w in claimed), return_exceptions=True)
  for webhook, verdict in zip(claimed, verdicts, strict=True):
    try:
      if isinstance(verdict, BaseException):
        raise verdict
      async with session.begin_nested():
        outcome = await _record(session, webhook, CronActor(), now, verdict)
      await session.commit()
    except Exception as e:
      # The lease stays on the row, so the next tick after it expires retries.
      summary.failed += 1
      log.warn("verification attempt errored", {"webhookId": str(webhook.id), "error": str(e)})
      continue
    if outcome.kind == "verified":
      summary.verified += 1
    elif outcome.kind == "failed":
      summary.failed += 1
    else:
      summary.skipped += 1
  return summary


@dataclass(frozen=True, slots=True)
class ManualVerificationResult:
  kind: Literal["not_found", "disabled", "already_verified", "cooldown", "verified", "failed", "superseded"]
  retry_after_seconds: int | None = None
  reason: str | None = None
  error: str | None = None


async def verify_webhook_now(
  session: AsyncSession,
  *,
  company_id: UUID,
  webhook_id: UUID,
  user_id: UUID,
  api_key_id: UUID | None,
  credential: CommitActor,
  now: datetime | None = None,
  pinned_fetch_impl: PinnedFetch | None = None,
) -> ManualVerificationResult:
  """The manual half, behind POST /webhooks/{id}/verify. Refuses a disabled webhook (re-enable first), answers an
  already verified one without contacting it, and allows one attempt per webhook per MANUAL_VERIFY_COOLDOWN_SECONDS:
  the cooldown is claimed with a conditional UPDATE (committed before the request), so two concurrent calls cannot both
  reach the endpoint."""
  now = _floor_ms(now) if now is not None else _now()
  row = (
    await session.execute(
      text(f"SELECT {_VERIFIABLE}, active, disabled_at, verified_at, verification_last_attempt_at FROM webhooks WHERE company_id = :company_id AND id = :id"),
      {"company_id": company_id, "id": webhook_id},
    )
  ).first()
  if row is None:
    return ManualVerificationResult("not_found")
  m = row._mapping
  webhook = _verifiable(row)
  if not m["active"] or m["disabled_at"]:
    return ManualVerificationResult("disabled")
  if m["verified_at"]:
    return ManualVerificationResult("already_verified")

  cooldown = timedelta(seconds=MANUAL_VERIFY_COOLDOWN_SECONDS)
  last: datetime | None = m["verification_last_attempt_at"]
  if last is not None:
    # Whole milliseconds on both sides, as `now.getTime() - new Date(last).getTime()`.
    since_last = now - _floor_ms(last)
    if since_last < cooldown:
      remaining_ms = (cooldown - since_last) / timedelta(milliseconds=1)
      return ManualVerificationResult("cooldown", retry_after_seconds=max(1, math.ceil(remaining_ms / 1000)))

  # Compare-and-set on the last_attempt_at value just read (full precision): a concurrent attempt that started in
  # between has moved it, so this call matches no row and backs off.
  last_clause = "verification_last_attempt_at = :last" if last is not None else "verification_last_attempt_at IS NULL"
  claim = (
    await session.execute(
      text(
        "UPDATE webhooks SET verification_last_attempt_at = :now WHERE id = :id AND company_id = :company_id "  # noqa: ISC002
        f"AND webhook_url = :webhook_url AND verified_at IS NULL AND {last_clause} RETURNING id"
      ),
      {"now": now, "id": webhook.id, "company_id": company_id, "webhook_url": webhook.webhook_url, **({"last": last} if last is not None else {})},
    )
  ).all()
  if not claim:
    return ManualVerificationResult("cooldown", retry_after_seconds=MANUAL_VERIFY_COOLDOWN_SECONDS)
  await session.commit()

  outcome = await attempt_webhook_verification(
    session, webhook, ApiKeyActor(user_id=user_id, api_key_id=api_key_id, credential=credential), now=now, pinned_fetch_impl=pinned_fetch_impl
  )
  if isinstance(outcome, OutcomeVerified):
    return ManualVerificationResult("verified")
  if isinstance(outcome, OutcomeFailed):
    return ManualVerificationResult("failed", reason=outcome.reason, error=outcome.error)
  return ManualVerificationResult("superseded")
