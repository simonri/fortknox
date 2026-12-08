"""Ports of src/lib/webhooks/__tests__/signing.test.ts, public-events.test.ts and handler-subscriptions.test.ts.

The signing vectors are fixed, not recomputed by the code under test (cross-checked with `openssl dgst -sha256 -hmac`
in the TS).
"""

from collections.abc import Callable

import pytest
from api.events.bus import EventBus
from api.webhooks import handler
from api.webhooks.public_events import (
  PUBLIC_WEBHOOK_EVENT_GROUPS,
  PUBLIC_WEBHOOK_EVENTS,
  SCOPED_EVENT_FAMILIES,
  RefusedEventFamily,
  ScopedEventFamilyScope,
  closed_event_families,
  is_event_of_family,
  refused_event_family,
)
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

  def test_delivers_the_lock_date_move_in_the_periods_group_documented_with_every_payload_field(self) -> None:
    [periods] = [group for group in PUBLIC_WEBHOOK_EVENT_GROUPS if group.title == "Periods"]
    [entry] = [e for e in periods.events if e.type == "period.lock_date_changed"]
    assert entry.description is not None
    for field in ("previousLockDate", "lockDate", "direction", "via", "reopenedFiledVatPeriods"):
      assert f"`{field}`" in entry.description, field
    # The door, never the person: the payload names no user.
    assert "user" not in entry.description.lower()

  def test_documents_the_payment_reference_invoice_sent_carries(self) -> None:
    [invoicing] = [group for group in PUBLIC_WEBHOOK_EVENT_GROUPS if group.title == "Invoicing"]
    [entry] = [e for e in invoicing.events if e.type == "invoice.sent"]
    for field in ("payment_reference", "payment_reference_type"):
      assert f"`{field}`" in (entry.description or ""), field

  def test_delivers_the_five_question_list_events_in_the_questions_group_documented_with_their_payload_fields_and_scope(self) -> None:
    [questions] = [group for group in PUBLIC_WEBHOOK_EVENT_GROUPS if group.title == "Questions"]
    assert [e.type for e in questions.events] == [
      "company_question.filed",
      "company_question.answered",
      "company_question.closed",
      "company_question.reopened",
      "company_question.prepared",
    ]
    assert "`agent:read`" in (questions.note or "")

    # Each event documents exactly the fields its payload carries beside companyId: the question by id and its state,
    # or the operation that was linked to it by id.
    documented_fields = {
      "company_question.filed": ["questionId", "status", "createdAt"],
      "company_question.answered": ["questionId", "status", "answeredVia", "answeredAt"],
      "company_question.closed": ["questionId", "status", "closeReason", "answeredVia", "answeredAt"],
      "company_question.reopened": ["questionId", "status", "createdAt"],
      "company_question.prepared": ["questionId", "operationId"],
    }
    all_fields = list(dict.fromkeys(f for fields in documented_fields.values() for f in fields))
    for event in questions.events:
      description = event.description or ""
      fields = documented_fields[event.type]
      for field in fields:
        assert f"`{field}`" in description, (event.type, field)
      for field in [candidate for candidate in all_fields if candidate not in fields]:
        assert f"`{field}`" not in description, (event.type, field)
      # The door, never the person: the payload names no user.
      assert "user" not in description.lower(), event.type

  @pytest.mark.needs_stub("api.public_v1.service.webhooks_md")
  def test_the_docs_page_describes_the_lock_date_payment_reference_and_question_events(self) -> None:
    # The WEBHOOKS_MD halves of the three cases above.
    from api.public_v1 import service as public_v1

    docs = public_v1.webhooks_md()
    for event_type in ("period.lock_date_changed", "invoice.sent", *(f"company_question.{n}" for n in ("filed", "answered", "closed", "reopened", "prepared"))):
      assert f"- `{event_type}`: " in docs, event_type

  @pytest.mark.needs_stub("api.public_v1.service.generate_open_api_spec")
  def test_is_exactly_the_event_type_enum_the_v1_create_endpoint_advertises(self) -> None:
    from api.public_v1 import service as public_v1

    spec = public_v1.generate_open_api_spec("https://unit.test")
    op = spec["paths"]["/api/v1/companies/{companyId}/webhooks"]["post"]
    assert op["requestBody"]["content"]["application/json"]["schema"]["properties"]["event_type"]["enum"] == list(PUBLIC_WEBHOOK_EVENTS)

  @pytest.mark.needs_stub("api.public_v1.service.generate_open_api_spec")
  def test_is_exactly_the_item_enum_of_the_v1_create_endpoint_event_types_list(self) -> None:
    from api.public_v1 import service as public_v1

    spec = public_v1.generate_open_api_spec("https://unit.test")
    op = spec["paths"]["/api/v1/companies/{companyId}/webhooks"]["post"]
    assert op["requestBody"]["content"]["application/json"]["schema"]["properties"]["event_types"]["items"]["enum"] == list(PUBLIC_WEBHOOK_EVENTS)

  @pytest.mark.needs_stub("api.public_v1.service.webhooks_md")
  def test_is_exactly_the_list_the_docs_page_renders(self) -> None:
    import re

    from api.public_v1 import service as public_v1

    section = public_v1.webhooks_md().split("## Event types")[1].split("## Payload shape")[0]
    assert re.findall(r"^- `([a-z_]+\.[a-z_]+)`", section, re.M) == list(PUBLIC_WEBHOOK_EVENTS)
    for group in PUBLIC_WEBHOOK_EVENT_GROUPS:
      assert f"**{group.title}**" in section


def holding(*held: ScopedEventFamilyScope) -> Callable[[ScopedEventFamilyScope], bool]:
  return lambda scope: scope in held


def scope_of(event_type: str) -> list[str]:
  return [family.scope for family in SCOPED_EVENT_FAMILIES if is_event_of_family(family, event_type)]


class TestScopedEventFamilies:
  """The one table the doors ask (webhook create, update and retry, and GET /events) for the scope an event type needs
  on top of the surface's own."""

  def test_puts_the_payroll_events_behind_payroll_read_and_the_question_list_events_behind_agent_read(self) -> None:
    assert {t: scope_of(t) for t in PUBLIC_WEBHOOK_EVENTS if scope_of(t)} == {
      "salary_run.created": ["payroll:read"],
      "salary_run.approved": ["payroll:read"],
      "salary_run.booked": ["payroll:read"],
      "agi.generated": ["payroll:read"],
      "company_question.filed": ["agent:read"],
      "company_question.answered": ["agent:read"],
      "company_question.closed": ["agent:read"],
      "company_question.reopened": ["agent:read"],
      "company_question.prepared": ["agent:read"],
    }

  def test_names_the_scope_in_the_docs_heading_of_every_group_that_holds_a_scoped_event(self) -> None:
    for group in PUBLIC_WEBHOOK_EVENT_GROUPS:
      for scope in dict.fromkeys(s for event in group.events for s in scope_of(event.type)):
        assert f"`{scope}`" in (group.note or ""), group.title

  def test_lists_the_families_whose_scope_the_caller_does_not_hold(self) -> None:
    assert [f.scope for f in closed_event_families(holding())] == ["payroll:read", "agent:read"]
    assert [f.scope for f in closed_event_families(holding("payroll:read"))] == ["agent:read"]
    assert closed_event_families(holding("payroll:read", "agent:read")) == []

  def test_refuses_a_listed_type_of_a_family_whose_scope_the_caller_does_not_hold_naming_the_scope_and_the_types(self) -> None:
    assert refused_event_family(["invoice.paid", "salary_run.booked", "agi.generated"], holding()) == RefusedEventFamily(
      scope="payroll:read", event_types=["salary_run.booked", "agi.generated"]
    )
    assert refused_event_family(["invoice.paid", "company_question.filed", "company_question.closed"], holding("payroll:read")) == RefusedEventFamily(
      scope="agent:read", event_types=["company_question.filed", "company_question.closed"]
    )

  def test_refuses_nothing_when_the_caller_holds_the_scope_or_when_no_listed_type_is_scoped(self) -> None:
    assert refused_event_family(["company_question.answered"], holding("agent:read")) is None
    assert refused_event_family(["salary_run.booked", "company_question.answered"], holding("payroll:read", "agent:read")) is None
    assert refused_event_family(["invoice.paid", "period.locked"], holding()) is None
    assert refused_event_family([], holding()) is None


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
