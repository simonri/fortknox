"""Port of src/lib/vat/__tests__/check-review-service.test.ts. The declaration, its verdict and the period's dates are
reports' (faked as the TS suite mocked them); the reviews are rows of the real vat_check_reviews."""

from typing import Any

import pytest
from api.reports import service as reports
from api.reports import vat_close_check, vat_declaration
from api.tests.vat.conftest import Filer
from api.vat.check_review_service import VatCheckReviewTarget, mark_vat_check_reviewed, preview_vat_check_review, withdraw_vat_check_review
from api.vat.check_review_store import insert_vat_check_review_row
from api.vat.check_reviews import vat_check_fingerprint
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

DECLARATION = {
  "period": {"type": "yearly", "year": 2026, "period": 1, "start": "2025-10-19", "end": "2026-09-30"},
  "rutor": {"ruta22": 1200, "ruta30": 300, "ruta48": 300},
  "rcBasisByRate": {"r25": 1200, "r12": 0, "r6": 0},
}
GAPS = [{"entryId": "je-a9", "rcOutputAccount": "2614", "rcOutputAmount": 100, "missingBasisAmount": 400}]
ADVISORY = {
  "code": "RC_BASIS_MISSING",
  "status": "WARNING",
  "message": "1 verifikation i perioden har fiktiv moms...",
  "rutor": ["ruta20", "ruta21", "ruta22", "ruta23", "ruta24", "ruta30", "ruta31", "ruta32"],
}
FINGERPRINT = vat_check_fingerprint(ADVISORY, {"declaration": DECLARATION, "gaps": GAPS})
TARGET = VatCheckReviewTarget(period_type="yearly", year=2026, period=1, check_code="RC_BASIS_MISSING")
STORED_PERIOD: Any = {"type": "yearly", "start": "2025-10-19", "end": "2026-09-30"}


class Reports:
  """reports' answers, and what it was asked."""

  def __init__(self) -> None:
    self.checks: list[dict[str, Any]] = [ADVISORY]
    self.gaps: list[dict[str, Any]] | None = GAPS
    self.calls: list[tuple[Any, ...]] = []

  async def calculate(self, session: Any, company_id: Any, period_type: str, year: int, period: int, *, fiscal_period_id: Any = None) -> Any:
    self.calls.append(("declaration", company_id, period_type, year, period, fiscal_period_id))
    return DECLARATION

  async def verdict(self, session: Any, company_id: Any, declaration: Any, **options: Any) -> Any:
    self.calls.append(("verdict", company_id, declaration is DECLARATION, options))
    return {"checks": self.checks, "blocked": any(check["status"] == "ERROR" for check in self.checks), "gaps": self.gaps}

  async def dates(self, session: Any, company_id: Any, *period: Any) -> Any:
    return {"start": "2025-10-19", "end": "2026-09-30", "source": "fiscal_period"}


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Reports:
  books = Reports()
  monkeypatch.setattr(vat_declaration, "calculate_vat_declaration", books.calculate)
  monkeypatch.setattr(vat_close_check, "vat_filing_verdict", books.verdict)
  monkeypatch.setattr(reports, "resolve_period_dates", books.dates)
  return books


async def rows(filer: Filer) -> list[dict[str, Any]]:
  result = await filer.session.execute(
    text("SELECT * FROM vat_check_reviews WHERE company_id = :c ORDER BY created_at, xmin::text::bigint"), {"c": filer.company_id}
  )
  return [dict(row) for row in result.mappings()]


async def store(filer: Filer, fingerprint: str, note: str | None = None) -> None:
  """A review made the day before."""
  await insert_vat_check_review_row(
    filer.session,
    company_id=filer.company_id,
    period=STORED_PERIOD,
    check_code="RC_BASIS_MISSING",
    action="reviewed",
    fingerprint=fingerprint,
    note=note,
    source="web",
    actor=filer.user_id,
  )
  await backdate(filer)


async def backdate(filer: Filer) -> None:
  """One transaction gives every row the same now(): the rows so far become a day older, past the append-only trigger."""
  await filer.session.execute(text("SET LOCAL session_replication_role = replica"))
  await filer.session.execute(text("UPDATE vat_check_reviews SET created_at = created_at - interval '1 day' WHERE company_id = :c"), {"c": filer.company_id})
  await filer.session.execute(text("SET LOCAL session_replication_role = origin"))


class TestMarkVatCheckReviewed:
  async def test_recomputes_the_finding_and_stores_its_fingerprint_in_the_persons_name(self, filer: Filer, books: Reports) -> None:
    target = VatCheckReviewTarget(period_type="yearly", year=2026, period=1, check_code="RC_BASIS_MISSING", fiscal_period_id="fp-1")
    result = await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, target, note="  Basbeloppet är bokat i A61  ", source="web")
    # Not a cash company: the verdict gets no cut-off facts.
    assert books.calls == [
      ("declaration", filer.company_id, "yearly", 2026, 1, "fp-1"),
      ("verdict", filer.company_id, True, {"fiscal_period_id": "fp-1", "kontantmetod_cutoff": None}),
    ]
    (row,) = await rows(filer)
    assert {key: str(value) for key, value in row.items() if key not in ("id", "created_at", "company_id")} == {
      "period_type": "yearly",
      "period_start": "2025-10-19",
      "period_end": "2026-09-30",
      "check_code": "RC_BASIS_MISSING",
      "action": "reviewed",
      "fingerprint": FINGERPRINT,
      "note": "Basbeloppet är bokat i A61",
      "source": "web",
      "actor": str(filer.user_id),
    }
    assert result["ok"]
    assert result["data"].items() >= {"fingerprint": FINGERPRINT, "reviewed_by": str(filer.user_id), "source": "web", "changed": True}.items()

  async def test_refuses_an_error_and_a_finding_the_period_does_not_show(self, filer: Filer, books: Reports) -> None:
    books.checks = [{**ADVISORY, "status": "ERROR"}]
    assert await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, source="web") == {
      "ok": False,
      "code": "VAT_CHECK_NOT_REVIEWABLE",
    }
    books.checks = []
    assert await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, source="web") == {"ok": False, "code": "VAT_CHECK_NOT_FOUND"}
    assert await rows(filer) == []

  async def test_refuses_the_scan_unavailable_warning(self, filer: Filer, books: Reports) -> None:
    books.gaps = None
    assert await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, source="web") == {
      "ok": False,
      "code": "VAT_CHECK_NOT_REVIEWABLE",
    }

  async def test_refuses_figures_that_moved_since_the_caller_saw_them(self, filer: Filer, books: Reports) -> None:
    result = await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, expected_fingerprint="v1:ffffffffffffffff", source="agent")
    assert result == {"ok": False, "code": "VAT_CHECK_CHANGED"}
    assert await rows(filer) == []

  async def test_answers_a_dry_run_with_the_finding_and_its_fingerprint(self, filer: Filer, books: Reports) -> None:
    result = await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, source="agent", dry_run=True)
    assert result == {
      "ok": True,
      "dry_run": True,
      "preview": {
        "period": STORED_PERIOD,
        "check_code": "RC_BASIS_MISSING",
        "message": ADVISORY["message"],
        "fingerprint": FINGERPRINT,
        "current_review": None,
      },
    }
    assert await rows(filer) == []

  async def test_writes_nothing_when_the_same_review_is_in_force_and_a_new_row_for_a_new_note(self, filer: Filer, books: Reports) -> None:
    await store(filer, FINGERPRINT, "A61")
    same = await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, note="A61", source="agent")
    assert same["data"].items() >= {"changed": False, "reviewed_by": str(filer.user_id), "source": "web"}.items()
    assert len(await rows(filer)) == 1
    renoted = await mark_vat_check_reviewed(filer.session, filer.company_id, filer.user_id, TARGET, note="A61 och A62", source="agent")
    assert renoted["data"].items() >= {"changed": True, "source": "agent"}.items()
    assert [row["note"] for row in await rows(filer)] == ["A61", "A61 och A62"]

  async def test_treats_a_stored_review_of_other_figures_as_no_review(self, filer: Filer, books: Reports) -> None:
    await store(filer, "v1:0000000000000000")
    outcome = await preview_vat_check_review(filer.session, filer.company_id, TARGET)
    assert outcome["ok"]
    assert outcome["preview"]["current_review"] is None


class TestWithdrawVatCheckReview:
  async def test_appends_a_withdrawal_for_a_review_in_force(self, filer: Filer, books: Reports) -> None:
    await store(filer, FINGERPRINT)
    result = await withdraw_vat_check_review(filer.session, filer.company_id, filer.user_id, TARGET, source="web")
    assert result == {"ok": True, "data": {"period": STORED_PERIOD, "check_code": "RC_BASIS_MISSING", "withdrawn": True}}
    row = (await rows(filer))[-1]
    assert (row["action"], row["fingerprint"], row["actor"]) == ("withdrawn", None, filer.user_id)
    # Keyed by the period's dates only: no recompute of the declaration.
    assert books.calls == []

  async def test_answers_not_found_when_nothing_is_reviewed(self, filer: Filer, books: Reports) -> None:
    assert await withdraw_vat_check_review(filer.session, filer.company_id, filer.user_id, TARGET, source="web") == {
      "ok": False,
      "code": "VAT_CHECK_REVIEW_NOT_FOUND",
    }
    assert await rows(filer) == []
