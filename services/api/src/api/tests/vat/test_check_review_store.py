"""Port of src/lib/vat/__tests__/check-review-store.test.ts, on the real vat_check_reviews."""

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from api.tests.fixtures.pg import insert_user
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat.check_review_store import insert_vat_check_review_row, list_vat_check_reviews
from api.vat.repository import VatCheckReviewRepository
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

PERIOD = {"start": "2025-10-19", "end": "2026-09-30"}


async def store(filer: Filer, code: str, at: str, fingerprint: str | None, *, actor: UUID | None = None, note: str | None = None, **columns: Any) -> None:
  row = {
    "company_id": filer.company_id,
    "period_type": "yearly",
    "period_start": datetime(2025, 10, 19).date(),
    "period_end": datetime(2026, 9, 30).date(),
    "check_code": code,
    "action": "reviewed" if fingerprint else "withdrawn",
    "fingerprint": fingerprint,
    "note": note,
    "source": "web",
    "actor": actor or filer.user_id,
    "created_at": datetime.fromisoformat(at),
    **columns,
  }
  await filer.session.execute(text(f"INSERT INTO vat_check_reviews ({', '.join(row)}) VALUES ({', '.join(f':{name}' for name in row)})"), row)


class TestListVatCheckReviews:
  async def test_keeps_the_latest_row_per_code_drops_a_withdrawn_one_and_filters_by_company_and_period(self, make_filer: MakeFiler) -> None:
    filer, other = await make_filer(), await make_filer()
    anna = await insert_user(filer.session)
    await filer.session.execute(
      text("""
        INSERT INTO profiles (id, email, full_name) VALUES (:id, 'anna@example.se', ' Anna Andersson ')
        ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, full_name = EXCLUDED.full_name
      """),
      {"id": anna},
    )
    await store(filer, "RC_INPUT_VAT_MISMATCH", "2026-10-15T10:00:00Z", None)
    await store(filer, "RC_BASIS_MISSING", "2026-10-15T09:00:00Z", "v1:1111111111111111", actor=anna, note="A61", source="agent")
    await store(filer, "RC_INPUT_VAT_MISMATCH", "2026-10-14T09:00:00Z", "v1:2222222222222222")
    await store(filer, "RC_BASIS_MISSING", "2026-10-13T09:00:00Z", "v1:3333333333333333", note="old")
    await store(filer, "RUTA49_MISMATCH", "2026-10-13T09:00:00Z", "v1:4444444444444444", period_end=datetime(2026, 6, 30).date())
    await store(other, "RUTA49_MISMATCH", "2026-10-13T09:00:00Z", "v1:5555555555555555")

    assert await list_vat_check_reviews(filer.session, filer.company_id, PERIOD, with_labels=True) == [
      {
        "check_code": "RC_BASIS_MISSING",
        "fingerprint": "v1:1111111111111111",
        "reviewed_at": "2026-10-15T09:00:00+00:00",
        "reviewed_by": str(anna),
        "reviewed_by_label": "Anna Andersson",
        "note": "A61",
        "source": "agent",
      }
    ]

  async def test_answers_without_names_when_the_profiles_cannot_be_read(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(repository: VatCheckReviewRepository, user_ids: Any) -> Any:
      await repository.session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(VatCheckReviewRepository, "list_profiles", fail)
    await store(filer, "RC_BASIS_MISSING", "2026-10-15T09:00:00Z", "v1:1111111111111111")
    (review,) = await list_vat_check_reviews(filer.session, filer.company_id, PERIOD, with_labels=True)
    assert review["reviewed_by_label"] is None

  async def test_raises_a_read_failure_for_the_caller_to_decide_on(self, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(repository: VatCheckReviewRepository, start: str, end: str) -> Any:
      raise RuntimeError("db down")

    monkeypatch.setattr(VatCheckReviewRepository, "list_for_period", fail)
    with pytest.raises(RuntimeError, match="db down"):
      await list_vat_check_reviews(filer.session, filer.company_id, PERIOD)


async def test_insert_writes_the_period_by_its_dates_and_drops_a_fingerprint_on_a_withdrawal(filer: Filer) -> None:
  created_at = await insert_vat_check_review_row(
    filer.session,
    company_id=filer.company_id,
    period={"type": "yearly", "start": PERIOD["start"], "end": PERIOD["end"]},
    check_code="RC_BASIS_MISSING",
    action="withdrawn",
    fingerprint="v1:1111111111111111",
    note=None,
    source="web",
    actor=filer.user_id,
  )
  row = dict((await filer.session.execute(text("SELECT * FROM vat_check_reviews WHERE company_id = :c"), {"c": filer.company_id})).mappings().one())
  assert datetime.fromisoformat(created_at) == row.pop("created_at")
  del row["id"]
  assert {key: str(value) if value is not None else None for key, value in row.items()} == {
    "company_id": str(filer.company_id),
    "period_type": "yearly",
    "period_start": "2025-10-19",
    "period_end": "2026-09-30",
    "check_code": "RC_BASIS_MISSING",
    "action": "withdrawn",
    "fingerprint": None,
    "note": None,
    "source": "web",
    "actor": str(filer.user_id),
  }
