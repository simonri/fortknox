"""src/lib/intake/partner-delivery.ts has no test file of its own upstream (its route and the extension's pipeline test
it); these pin the port: the channel context and the business-key lookup on real Postgres."""

from typing import Any
from uuid import uuid4

import pytest
from api.documents import repository
from api.documents.arrivals import link_arrival_outputs, record_arrival
from api.documents.partner_delivery import PARTNER_DELIVERY_SOURCE, find_partner_delivery, partner_channel_context
from api.documents.repository import Fetched
from api.tests.documents.conftest import seed
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession


class TestPartnerChannelContext:
  def test_files_a_delivery_under_the_partner_door_with_its_trimmed_key_label_and_reference(self) -> None:
    assert partner_channel_context(key_label="  Billo  ", external_ref="ext-1") == {
      "channel": "partner_api",
      "intake_source": "partner_api",
      "partner_key_label": "Billo",
      "external_ref": "ext-1",
    }

  def test_caps_the_label_at_200_utf16_units_and_answers_none_for_a_blank_one(self) -> None:
    assert partner_channel_context(key_label="😀" * 150, external_ref=None)["partner_key_label"] == "😀" * 100
    assert partner_channel_context(key_label="   ", external_ref=None)["partner_key_label"] is None
    assert partner_channel_context(key_label=None, external_ref=None) == {
      "channel": "partner_api",
      "intake_source": "partner_api",
      "partner_key_label": None,
      "external_ref": None,
    }


async def partner_arrival(session: AsyncSession, seeded: Seeded, external_ref: str) -> dict[str, Any]:
  recorded = await record_arrival(
    session,
    {
      "company_id": str(seeded.company_id),
      "source": PARTNER_DELIVERY_SOURCE,
      "source_ref": external_ref,
      "received_at": "2026-10-15T08:00:00Z",
      "fetched_by": {"type": "api_key", "user_id": str(seeded.user_id)},
      "original_ref": {"path": f"documents/{seeded.company_id}/u/faktura.pdf", "sha256": "d" * 64},
    },
  )
  assert recorded is not None
  return recorded["arrival"]


@pytest.mark.asyncio
class TestFindPartnerDelivery:
  async def test_finds_the_first_delivery_under_the_reference_with_its_document_and_inbox_item(self, session: AsyncSession, seeded: Seeded) -> None:
    arrival = await partner_arrival(session, seeded, "ext-1")
    document_id, item_id = str(uuid4()), str(uuid4())
    await link_arrival_outputs(
      session,
      arrival,
      [
        {"kind": "inbox_item", "id": item_id, "role": "attachment", "position": 1},
        {"kind": "document", "id": document_id, "role": "attachment", "position": 0},
      ],
    )
    assert await find_partner_delivery(session, seeded.company_id, "ext-1") == {
      "arrival_id": arrival["id"],
      "document_id": document_id,
      "inbox_item_id": item_id,
      "original_sha256": "d" * 64,
    }

  async def test_answers_none_for_a_reference_never_delivered_or_delivered_to_another_company(self, session: AsyncSession, seeded: Seeded) -> None:
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    await partner_arrival(session, other, "ext-2")
    assert await find_partner_delivery(session, seeded.company_id, "ext-2") is None
    assert await find_partner_delivery(session, seeded.company_id, "ext-never") is None

  async def test_answers_a_delivery_without_outputs_with_neither_id(self, session: AsyncSession, seeded: Seeded) -> None:
    arrival = await partner_arrival(session, seeded, "ext-3")
    hit = await find_partner_delivery(session, seeded.company_id, "ext-3")
    assert hit == {"arrival_id": arrival["id"], "document_id": None, "inbox_item_id": None, "original_sha256": "d" * 64}

  async def test_a_failed_read_answers_none_so_the_delivery_files_through_content_dedupe(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await partner_arrival(session, seeded, "ext-4")

    async def refused(*_: Any) -> Fetched:
      return Fetched(rows=[], error={"message": "permission denied for table arrivals"})

    monkeypatch.setattr(repository, "fetch", refused)
    assert await find_partner_delivery(session, seeded.company_id, "ext-4") is None
