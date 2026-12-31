"""Port of src/extensions/general/whatsapp-inbox/__tests__/last-event.test.ts."""

import pytest
from api.whatsapp.conversation import COMPANY_CHOICE_EXPIRED, STAGED_AWAITING_COMPANY
from api.whatsapp.last_event import LastInboundEventKind, summarize_inbound_event


def summary(status: str, error: str | None = None, item: str | None = None) -> LastInboundEventKind:
  return summarize_inbound_event({"processing_status": status, "error_message": error, "inbox_item_id": item})


def test_maps_terminal_statuses_to_the_closed_panel_enum() -> None:
  assert summary("done", None, "item-1") == "filed"
  assert summary("done") == "handled"
  assert summary("received") == "processing"
  assert summary("processing") == "processing"
  assert summary("error", "Media exceeds the size limit") == "failed"


@pytest.mark.parametrize(
  ("reason", "kind"),
  [
    (STAGED_AWAITING_COMPANY, "awaiting_company"),
    (COMPANY_CHOICE_EXPIRED, "failed"),
    ("Duplicate document (sha256)", "duplicate"),
    ("Rate limited", "rate_limited"),
    ("Unsupported media type: video/mp4", "unsupported"),
    ("Muted by stopp: message not read", "muted"),
    ("Stale interactive tap after the question closed", "declined"),
    (None, "declined"),
  ],
)
def test_splits_skipped_rows_by_their_recorded_reason(reason: str | None, kind: str) -> None:
  assert summary("skipped", reason) == kind
