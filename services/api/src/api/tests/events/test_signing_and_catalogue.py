"""Ports of src/lib/webhooks/__tests__/signing.test.ts, public-events.test.ts and handler-subscriptions.test.ts.

The signing vectors are fixed, not recomputed by the code under test (cross-checked with `openssl dgst -sha256 -hmac`
in the TS).
"""

import pytest
from api.events.bus import EventBus
from api.webhooks import handler
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENT_GROUPS, PUBLIC_WEBHOOK_EVENTS
from api.webhooks.signing import SignatureRefused, SignatureVerified, generate_webhook_secret, sign_payload, verify_signature_header

SECRET = "qv_whsec_5f2b8c1d9e7a4b3c"
T = 1790000000  # 2026-09-21T14:13:20Z
BODY = (
  '{"eventId":"evt_01J9ZK3Q8X","eventType":"document_delivery","integrationId":"int-1","globalTransactionId":"int-1",'  # noqa: ISC002
  '"direction":"outgoing","status":{"status":"processed"}}'
)
V1 = "0b28bc4ae53a95f08964407393255dbdcd5718cad0699be64be185ebf80c2c4a"
V1_OLD_SECRET = "801926c8f1e2f1c42e3aabb46a019d9d011230006b79057b8ea45ff2cc73ba6b"
"""The same body signed with a previous secret, as sent during a rotation overlap."""


def verify(header: str | None, raw_body: bytes | str = BODY.encode(), secret: str = SECRET, now: int = T) -> object:
  return verify_signature_header(header=header, raw_body=raw_body, secret=secret, now_seconds=now)


class TestFixedVectors:
  def test_accepts_the_vector_over_the_raw_bytes_and_over_the_same_text(self) -> None:
    assert verify(f"t={T},v1={V1}") == SignatureVerified(timestamp=T)
    assert verify(f"t={T},v1={V1}", raw_body=BODY).ok is True  # type: ignore[attr-defined]

  def test_matches_what_sign_payload_produces_for_the_same_inputs(self) -> None:
    assert sign_payload(body=BODY, secret=SECRET, timestamp=T).header == f"t={T},v1={V1}"

  def test_accepts_any_v1_entry_so_a_rotation_overlap_verifies(self) -> None:
    header = f"t={T},v1={V1_OLD_SECRET},v1={V1}"
    assert verify(header).ok is True  # type: ignore[attr-defined]
    assert verify(header, secret="qv_whsec_old_rotated").ok is True  # type: ignore[attr-defined]

  def test_tolerates_whitespace_around_entries_and_upper_case_hex(self) -> None:
    assert verify(f" t={T} , v1={V1.upper()} ").ok is True  # type: ignore[attr-defined]


class TestRefusals:
  def test_refuses_a_missing_or_empty_header(self) -> None:
    assert verify(None) == SignatureRefused("missing_header")
    assert verify("  ") == SignatureRefused("missing_header")

  def test_refuses_headers_without_a_timestamp_without_a_v1_with_a_non_numeric_or_doubled_t(self) -> None:
    # Fullwidth digits: the TS \d is [0-9] (no u flag).
    for header in [f"v1={V1}", f"t={T}", f"t=abc,v1={V1}", f"t={T},t={T},v1={V1}", f"t={T},v1=zz", "garbage", f"t=１７９,v1={V1}"]:
      assert verify(header) == SignatureRefused("malformed_header"), header

  def test_refuses_a_modified_body_one_byte(self) -> None:
    assert verify(f"t={T},v1={V1}", raw_body=BODY.replace("processed", "Processed").encode()) == SignatureRefused("signature_mismatch")

  def test_refuses_a_timestamp_changed_without_re_signing(self) -> None:
    assert verify(f"t={T + 1},v1={V1}", now=T + 1) == SignatureRefused("signature_mismatch")

  def test_refuses_the_wrong_secret(self) -> None:
    assert verify(f"t={T},v1={V1}", secret="another") == SignatureRefused("signature_mismatch")

  def test_refuses_an_authentic_request_older_or_newer_than_5_minutes(self) -> None:
    header = f"t={T},v1={V1}"
    assert verify(header, now=T + 300).ok is True  # type: ignore[attr-defined]
    assert verify(header, now=T + 301) == SignatureRefused("timestamp_outside_tolerance")
    assert verify(header, now=T - 301) == SignatureRefused("timestamp_outside_tolerance")


def test_generate_webhook_secret_is_64_hex_characters_and_fresh() -> None:
  secret = generate_webhook_secret()
  assert len(secret) == 64 and all(c in "0123456789abcdef" for c in secret)
  assert generate_webhook_secret() != secret


class TestPublicCatalogue:
  def test_has_no_duplicate_event_types_and_no_empty_groups(self) -> None:
    assert len(set(PUBLIC_WEBHOOK_EVENTS)) == len(PUBLIC_WEBHOOK_EVENTS)
    for group in PUBLIC_WEBHOOK_EVENT_GROUPS:
      assert len(group.events) > 0

  def test_includes_the_reconciliation_events_the_handler_delivers(self) -> None:
    for event_type in ("reconciliation.matched", "reconciliation.unmatched", "reconciliation.signed_off", "reconciliation.reopened"):
      assert event_type in PUBLIC_WEBHOOK_EVENTS

  @pytest.mark.needs_stub("api.public_v1 OpenAPI registry (src/lib/api/v1/registry.ts:generateOpenApiSpec)")
  def test_is_exactly_the_event_type_enum_the_v1_create_endpoint_advertises(self) -> None:
    from api.public_v1 import service as public_v1

    spec = public_v1.generate_open_api_spec("https://unit.test")  # type: ignore[attr-defined]
    op = spec["paths"]["/api/v1/companies/{companyId}/webhooks"]["post"]
    assert op["requestBody"]["content"]["application/json"]["schema"]["properties"]["event_type"]["enum"] == list(PUBLIC_WEBHOOK_EVENTS)

  @pytest.mark.needs_stub("api.public_v1 docs content (src/lib/docs/content/webhooks.ts:WEBHOOKS_MD)")
  def test_is_exactly_the_list_the_docs_page_renders(self) -> None:
    import re

    from api.public_v1 import service as public_v1

    section = public_v1.WEBHOOKS_MD.split("## Event types")[1].split("## Payload shape")[0]  # type: ignore[attr-defined]
    assert re.findall(r"^- `([a-z_]+\.[a-z_]+)`", section, re.M) == list(PUBLIC_WEBHOOK_EVENTS)
    for group in PUBLIC_WEBHOOK_EVENT_GROUPS:
      assert f"**{group.title}**" in section


def test_register_webhook_handler_subscribes_to_every_catalogued_event_type_and_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
  bus = EventBus()
  subscribed: list[str] = []
  original_on = bus.on

  def on(event_type: str, fn: object, **kw: object) -> object:
    subscribed.append(event_type)
    return original_on(event_type, fn, **kw)  # type: ignore[arg-type]

  monkeypatch.setattr(bus, "on", on)
  monkeypatch.setattr(handler, "_registered", [])
  handler.register_webhook_handler(bus)
  assert sorted(subscribed) == sorted(PUBLIC_WEBHOOK_EVENTS)
