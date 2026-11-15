"""Port of src/lib/email/__tests__/standard-webhook.test.ts."""

import base64
import hashlib
import hmac
import json
import os

from api.mailer.standard_webhook import verify_standard_webhook_signature

KEY = os.urandom(24)
SECRET = f"v1,whsec_{base64.b64encode(KEY).decode()}"

NOW_MS = 1_754_000_000_000
NOW_SECONDS = str(NOW_MS // 1000)
PAYLOAD = json.dumps({"hello": "world"}, separators=(",", ":"))


def sign(id_: str, timestamp: str, payload: str, key: bytes = KEY) -> str:
  sig = base64.b64encode(hmac.new(key, f"{id_}.{timestamp}.{payload}".encode(), hashlib.sha256).digest()).decode()
  return f"v1,{sig}"


class TestVerifyStandardWebhookSignature:
  def test_accepts_a_valid_v1_signature(self) -> None:
    assert (
      verify_standard_webhook_signature(
        secret=SECRET, payload=PAYLOAD, id="msg_1", timestamp=NOW_SECONDS, signature=sign("msg_1", NOW_SECONDS, PAYLOAD), now_ms=NOW_MS
      )
      is True
    )

  def test_accepts_the_whsec_only_secret_format(self) -> None:
    assert (
      verify_standard_webhook_signature(
        secret=f"whsec_{base64.b64encode(KEY).decode()}",
        payload=PAYLOAD,
        id="msg_1",
        timestamp=NOW_SECONDS,
        signature=sign("msg_1", NOW_SECONDS, PAYLOAD),
        now_ms=NOW_MS,
      )
      is True
    )

  def test_accepts_a_space_separated_signature_list_with_one_matching_entry(self) -> None:
    other = sign("msg_1", NOW_SECONDS, PAYLOAD, os.urandom(24))
    good = sign("msg_1", NOW_SECONDS, PAYLOAD)
    assert (
      verify_standard_webhook_signature(secret=SECRET, payload=PAYLOAD, id="msg_1", timestamp=NOW_SECONDS, signature=f"{other} {good}", now_ms=NOW_MS) is True
    )

  def test_rejects_a_signature_computed_with_a_different_key(self) -> None:
    assert (
      verify_standard_webhook_signature(
        secret=SECRET,
        payload=PAYLOAD,
        id="msg_1",
        timestamp=NOW_SECONDS,
        signature=sign("msg_1", NOW_SECONDS, PAYLOAD, os.urandom(24)),
        now_ms=NOW_MS,
      )
      is False
    )

  def test_rejects_a_tampered_payload(self) -> None:
    assert (
      verify_standard_webhook_signature(
        secret=SECRET, payload=PAYLOAD + "x", id="msg_1", timestamp=NOW_SECONDS, signature=sign("msg_1", NOW_SECONDS, PAYLOAD), now_ms=NOW_MS
      )
      is False
    )

  def test_rejects_missing_headers(self) -> None:
    assert (
      verify_standard_webhook_signature(
        secret=SECRET, payload=PAYLOAD, id=None, timestamp=NOW_SECONDS, signature=sign("msg_1", NOW_SECONDS, PAYLOAD), now_ms=NOW_MS
      )
      is False
    )

  def test_rejects_a_timestamp_outside_the_replay_tolerance(self) -> None:
    stale = str(NOW_MS // 1000 - 3600)
    assert (
      verify_standard_webhook_signature(secret=SECRET, payload=PAYLOAD, id="msg_1", timestamp=stale, signature=sign("msg_1", stale, PAYLOAD), now_ms=NOW_MS)
      is False
    )

  def test_ignores_non_v1_signature_versions(self) -> None:
    sig = sign("msg_1", NOW_SECONDS, PAYLOAD)[3:]
    assert verify_standard_webhook_signature(secret=SECRET, payload=PAYLOAD, id="msg_1", timestamp=NOW_SECONDS, signature=f"v1a,{sig}", now_ms=NOW_MS) is False
