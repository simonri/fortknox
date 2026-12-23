"""Port of src/lib/transactions/__tests__/dedup-preview.test.ts (10): preview_duplicates (api.transactions.dedup_preview)
with the early-ported ingest maps.

The TS queued each query's answer (booked map page(s), unbooked map, external_id chunk); here they are stored
transactions rows of the company. A booked row is one with a journal_entry_id (written with FK enforcement off, the
TS's `journal_entry_id: 'je-1'`). The pagination case keeps its scenario (1000 stored filler rows ahead of the twin)
although a direct query has no page cap.

At the f55bc8614 pin the preview runs ingest's own decision (decideIngestRow), mirrors included; the two mirror cases
are strict behind_pin on dedup-preview.ts (banking.delta.17, over ingest.ts of banking.delta.18).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.port_manifest import behind_pin
from api.transactions.dedup_preview import preview_duplicates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

mirror = behind_pin("files", "src/lib/transactions/dedup-preview.ts", "the preview runs decideIngestRow, with the cross-channel mirror")


def make_preview_row(**overrides: Any) -> dict[str, Any]:
  return {
    "date": "2024-06-15",
    "amount": -250.0,
    "description": "ICA Maxi Solna",
    "external_id": f"csv_lunar_{uuid4().hex[:6]}",
    "currency": "SEK",
    **overrides,
  }


async def stored(session: AsyncSession, company: UUID, user: User, *, booked: bool = False, **columns: Any) -> UUID:
  """A stored row in the preview's universe: the TS's queued `{date, amount, original_description, description,
  import_source, currency}` map row."""
  values: dict[str, Any] = {
    "tx_date": date(2024, 6, 15),
    "amount": Decimal("-250.00"),
    "description": "ICA Maxi Solna",
    "original_description": "ICA Maxi Solna",
    "import_source": "csv_lunar",
    **columns,
  }
  if booked:
    values["journal_entry_id"] = uuid4()
  async with replica(session):
    return await insert_transaction(session, company, user.id, **values)


async def test_flags_an_exact_external_id_hit_under_by_reason_external_id(session: AsyncSession, company: UUID, user: User) -> None:
  await stored(session, company, user, external_id="csv_lunar_stored", tx_date=date(2023, 1, 1), description="Annat", original_description="Annat")
  raw = make_preview_row(external_id="csv_lunar_stored")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == [0]
  assert result["duplicate_count"] == 1
  assert result["by_reason"] == {"external_id": 1, "content_bridge": 0}


async def test_flags_a_content_bridge_hit_same_date_ore_prefix_description_under_content_bridge(session: AsyncSession, company: UUID, user: User) -> None:
  # Stored CSV twin (unbooked import feed), its title a prefix of the incoming one; a different external id.
  await stored(session, company, user)
  raw = make_preview_row(description="ICA Maxi Solna Kortköp")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == [0]
  assert result["by_reason"] == {"external_id": 0, "content_bridge": 1}


async def test_flags_exactly_one_of_two_identical_incoming_rows_against_one_stored_twin(session: AsyncSession, company: UUID, user: User) -> None:
  await stored(session, company, user)
  rows = [make_preview_row(external_id="csv_lunar_a"), make_preview_row(external_id="csv_lunar_b")]

  result = await preview_duplicates(session, company, rows)

  assert result["duplicate_row_indexes"] == [0]
  assert result["duplicate_count"] == 1
  assert result["by_reason"]["content_bridge"] == 1


async def test_does_not_flag_a_same_date_ore_row_whose_description_does_not_bridge(session: AsyncSession, company: UUID, user: User) -> None:
  await stored(session, company, user)
  raw = make_preview_row(description="Coop Stockholm")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == []
  assert result["duplicate_count"] == 0


async def test_does_not_flag_across_currencies(session: AsyncSession, company: UUID, user: User) -> None:
  # Stored EUR vs incoming SEK, same öre and title: a stored 250,00 EUR row is not the incoming 250,00 SEK row.
  await stored(session, company, user, currency="EUR")
  raw = make_preview_row(currency="SEK")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == []
  assert result["duplicate_count"] == 0


async def test_flags_a_twin_stored_after_1000_filler_rows(session: AsyncSession, company: UUID, user: User) -> None:
  # The TS served the twin on fetchAllRows' second page; 1000 booked filler rows in other (date, öre) buckets of the
  # batch's range sit ahead of it here.
  je = uuid4()
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, original_description, amount, currency, import_source, journal_entry_id)
      SELECT gen_random_uuid(), :u, :c, DATE '2024-06-15', 'Filler ' || i, 'Filler ' || i, -(i + 1), 'SEK', 'csv_lunar', :je
      FROM generate_series(0, 999) AS i WHERE i + 1 <> 250
    """),
    {"u": user.id, "c": company, "je": je},
  )
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, original_description, amount, currency, import_source, journal_entry_id)
      VALUES (gen_random_uuid(), :u, :c, DATE '2024-06-01', 'Filler 249', 'Filler 249', -250, 'SEK', 'csv_lunar', :je)
    """),
    {"u": user.id, "c": company, "je": je},
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  await stored(session, company, user, booked=True)
  raw = make_preview_row()

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == [0]
  assert result["by_reason"]["content_bridge"] == 1


async def feed_twin(session: AsyncSession, company: UUID, user: User) -> None:
  """The bank feed's copy of the payment, under the OCR line instead of the payee."""
  await stored(
    session,
    company,
    user,
    description="Bg 5050-1055 OCR 12345",
    original_description="Bg 5050-1055 OCR 12345",
    import_source="enable_banking",
    bank_connection_id=uuid4(),
    external_id="eb_scope_2024-06-15_-25000_0",
  )


@mirror
async def test_flags_a_cross_channel_mirror_twin_whose_description_does_not_bridge(session: AsyncSession, company: UUID, user: User) -> None:
  await feed_twin(session, company, user)
  raw = make_preview_row(description="TELENOR", import_source="csv_lunar")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == [0]
  assert result["by_reason"] == {"external_id": 0, "content_bridge": 1}


@mirror
async def test_flags_a_re_import_of_a_seb_file_whose_rows_were_stored_under_the_lansforsakringar_id(session: AsyncSession, company: UUID, user: User) -> None:
  # crm#1491: the earlier import read the SEB file as Länsförsäkringar, so its rows (booked since) carry the Typ word as
  # description and another id.
  await stored(
    session,
    company,
    user,
    booked=True,
    description="Annan",
    original_description="Annan",
    import_source="csv_lansforsakringar",
    external_id="lansforsakringar_fedcba9876543210",
  )
  raw = make_preview_row(description="BRIDGEKLUBBEN AVGIFT", import_source="csv_seb", external_id="seb_0123456789abcdef")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == [0]
  assert result["by_reason"] == {"external_id": 0, "content_bridge": 1}


async def test_does_not_mirror_when_the_rows_carry_no_import_source(session: AsyncSession, company: UUID, user: User) -> None:
  await feed_twin(session, company, user)
  raw = make_preview_row(description="TELENOR")

  result = await preview_duplicates(session, company, [raw])

  assert result["duplicate_row_indexes"] == []


async def test_returns_an_empty_result_for_an_empty_batch_without_querying(session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  calls: list[Any] = []

  async def execute(*args: Any, **kwargs: Any) -> Any:
    calls.append(args)
    raise AssertionError("no query expected")

  monkeypatch.setattr(session, "execute", execute)
  result = await preview_duplicates(session, company, [])

  assert result == {"duplicate_row_indexes": [], "duplicate_count": 0, "by_reason": {"external_id": 0, "content_bridge": 0}}
  assert calls == []
