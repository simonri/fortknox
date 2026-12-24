"""Ports of src/lib/bank-feed/__tests__/page-arrival.test.ts (2) and return-url.test.ts (2): the arrival of one archived
bank page, over real rows, and the page a bank sends the browser back to."""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_document, refuse
from api.transactions.bank_feed_page_arrival import record_bank_feed_page_arrival
from api.transactions.bank_feed_return_url import (
  BANK_CONNECT_RETURN_PARAM,
  BANK_CONNECT_RETURN_SURFACES,
  bank_connect_return_url,
  is_bank_connect_return_surface,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def rows(session: AsyncSession, table: str, company: UUID) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(f"SELECT * FROM {table} WHERE company_id = :c"), {"c": company})).mappings()]


@pytest.mark.asyncio
class TestBankFeedPageArrivals:
  async def test_records_the_archived_page_as_a_bank_feed_arrival_pointing_at_its_own_bytes(self, session: AsyncSession, company: UUID, user: User) -> None:
    document = await insert_document(session, company, user.id, file_name="psd2-response_conn-1_acc-1_p1.json")
    page: dict[str, Any] = {"company_id": str(company), "user_id": str(user.id), "document_id": str(document), "connection_id": "conn-1"}
    await record_bank_feed_page_arrival(session, **page, account_uid="acc-1", page=1, aggregator="enable_banking")
    await record_bank_feed_page_arrival(session, **page, account_uid="acc-1", page=1, aggregator="enable_banking")

    [arrival] = await rows(session, "arrivals", company)
    expected = {
      "source": "bank_feed",
      "source_ref": str(document),
      "fetched_by": {"type": "system", "user_id": str(user.id), "label": "enable_banking"},
      "original_path": f"documents/{company}/{user.id}/{document}.pdf",
      "original_sha256": "a" * 64,
      "original_mime": "application/pdf",
      "original_size": 1024,
    }
    assert {k: arrival[k] for k in expected} == expected
    meta = {"aggregator": "enable_banking", "bank_connection_id": "conn-1", "account_uid": "acc-1", "page": 1, "document_id": str(document)}
    assert {k: arrival["source_meta"].get(k) for k in meta} == meta
    assert [(o["output_kind"], str(o["output_id"]), o["role"]) for o in await rows(session, "arrival_outputs", company)] == [
      ("document", str(document), "attachment")
    ]

  async def test_never_raises_whatever_the_database_says(self, session: AsyncSession, company: UUID, user: User) -> None:
    document = await insert_document(session, company, user.id)
    page: dict[str, Any] = {"company_id": str(company), "user_id": str(user.id), "document_id": str(document), "connection_id": "conn-1"}
    async with refuse(session, "arrivals", "INSERT"):
      await record_bank_feed_page_arrival(session, **page, account_uid="acc-1", page=1, aggregator="open_payments")
    assert await rows(session, "arrivals", company) == []

    class Broken:
      def begin_nested(self) -> Any:
        raise RuntimeError("no client")

    broken: Any = Broken()
    await record_bank_feed_page_arrival(broken, **page, account_uid="acc-1", page=1, aggregator="enable_banking")


class TestBankConnectReturnUrl:
  def test_names_the_connection_on_each_entry_points_own_page_on_the_given_origin(self) -> None:
    app, brand = "https://app.accounted.se", "https://brand.example.se"
    assert BANK_CONNECT_RETURN_PARAM == "bank_connect"
    assert bank_connect_return_url(app, "connections", "c-1") == f"{app}/settings/connections?bank_connect=c-1"
    assert bank_connect_return_url(app, "banking", "c-1") == f"{app}/settings/banking?bank_connect=c-1"
    assert bank_connect_return_url(brand, "onboarding", "c-1") == f"{brand}/onboarding/books?station=bank&bank_connect=c-1"

  def test_knows_its_surfaces_and_nothing_else(self) -> None:
    assert all(is_bank_connect_return_surface(surface) for surface in BANK_CONNECT_RETURN_SURFACES)
    assert not is_bank_connect_return_surface("/etc/passwd")
    assert not is_bank_connect_return_surface(None)

  def test_builds_the_signatory_page_from_the_links_token_and_refuses_one_without(self) -> None:
    assert bank_connect_return_url("https://app.accounted.se", "koppla", "c-1", token="a/b") == "https://app.accounted.se/koppla/a%2Fb?bank_connect=c-1"
    with pytest.raises(ValueError, match="link token"):
      bank_connect_return_url("https://app.accounted.se", "koppla", "c-1")
