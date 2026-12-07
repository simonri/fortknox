"""Port of src/lib/webhooks/__tests__/subscription-event-types.test.ts."""

from api.common.zod import OMIT, RefineCtx, ZodModel, ZString, safe_parse, zod_refine
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS
from api.webhooks.subscription_event_types import WebhookEventTypeListSchema, refine_webhook_event_type_fields, resolve_webhook_event_types


class _Fields(ZodModel):
  event_type: ZString | None = OMIT
  event_types: list[ZString] | None = OMIT

  @zod_refine
  def _refine(self) -> "_Fields":
    ctx = RefineCtx()
    refine_webhook_event_type_fields(self, ctx)
    ctx.done()
    return self


class TestResolveWebhookEventTypes:
  def test_prefers_event_types_and_collapses_duplicates_keeping_first_seen_order(self) -> None:
    assert resolve_webhook_event_types(_Fields(event_types=["invoice.paid", "period.locked", "invoice.paid"])) == ["invoice.paid", "period.locked"]

  def test_falls_back_to_the_single_event_type(self) -> None:
    assert resolve_webhook_event_types(_Fields(event_type="customer.created")) == ["customer.created"]

  def test_returns_null_when_neither_field_is_present(self) -> None:
    assert resolve_webhook_event_types(_Fields()) is None


class TestRefineWebhookEventTypeFields:
  def test_accepts_both_fields_when_event_type_is_listed(self) -> None:
    assert safe_parse(_Fields, {"event_type": "invoice.paid", "event_types": ["period.locked", "invoice.paid"]}).success is True

  def test_refuses_both_fields_when_event_type_is_not_listed(self) -> None:
    result = safe_parse(_Fields, {"event_type": "invoice.paid", "event_types": ["period.locked"]})
    assert result.success is False
    assert result.error is not None
    assert result.error.issues[0].path == ["event_type"]


class TestWebhookEventTypeListSchema:
  def test_accepts_every_catalogue_type_and_nothing_outside_it(self) -> None:
    assert safe_parse(WebhookEventTypeListSchema, [*PUBLIC_WEBHOOK_EVENTS]).success is True
    assert safe_parse(WebhookEventTypeListSchema, ["journal_entry.drafted"]).success is False
    assert safe_parse(WebhookEventTypeListSchema, []).success is False

  def test_accepts_the_five_question_list_types(self) -> None:
    assert (
      safe_parse(
        WebhookEventTypeListSchema,
        ["company_question.filed", "company_question.answered", "company_question.closed", "company_question.reopened", "company_question.prepared"],
      ).success
      is True
    )
