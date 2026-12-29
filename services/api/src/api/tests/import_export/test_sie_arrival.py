"""How an SIE import's file came in, recorded as an arrival (port of src/lib/import/__tests__/sie-arrival.test.ts, 6
cases), over real submissions."""

import hashlib
from typing import Any

import pytest
from api.sie import arrival, service
from api.sie.import_jobs import SIEJobDatabaseError
from api.sie.intake import SIERequestFile
from api.tests.import_export.sie_submission import MAPPINGS, OPTIONS, Submitter
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

CONTENT = '#FLAGGA 0\n#SIETYP 4\n#RAR 0 20260101 20261231\n#VER A 1 20260201 "Sale"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'


def sha(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()


async def submit_file(submit: Submitter, *rest: Any) -> dict[str, Any]:
  return await service.submit_sie_job(submit.session, submit.s.company_id, submit.s.user_id, CONTENT, MAPPINGS, OPTIONS, *rest)


async def arrivals(submit: Submitter) -> list[dict[str, Any]]:
  found = await submit.session.execute(text("SELECT * FROM arrivals WHERE company_id = :c"), {"c": submit.s.company_id})
  return [dict(row) for row in found.mappings()]


async def test_an_uploaded_file_points_at_the_archived_original_bytes(submit: Submitter) -> None:
  raw = CONTENT.encode("cp437")
  job = await submit_file(submit, SIERequestFile("bokforing.se", raw, "application/octet-stream"))
  [row] = await arrivals(submit)
  assert (row["source"], row["source_ref"]) == ("sie", str(job["id"]))
  assert row["fetched_by"] == {"type": "user", "user_id": str(submit.s.user_id)}
  assert row["original_path"] == f"{submit.s.company_id}/sie-originals/{sha(raw)}.se"
  assert (row["original_sha256"], row["original_mime"], row["original_size"]) == (sha(raw), "application/octet-stream", len(raw))
  assert row["source_meta"] == {
    "kind": "sie",
    "via": "app",
    "sie_import_id": str(job["id"]),
    "filename": OPTIONS["filename"],
    "file_hash": sha(CONTENT.encode()),
    "original_format": "original_bytes",
    "fiscal_year_start": "2026-01-01",
    "fiscal_year_end": "2026-12-31",
    "original_bucket": "sie-files",
  }


async def test_provided_text_points_at_the_archived_job_file_under_the_door_it_names(submit: Submitter) -> None:
  approver = {"type": "user", "user_id": str(submit.s.user_id), "label": "mcp-approval"}
  await submit_file(submit, None, "sie_file", {"source": "sie", "via": "mcp", "fetchedBy": approver})
  [row] = await arrivals(submit)
  data = CONTENT.encode()
  assert (row["source"], row["fetched_by"]) == ("sie", approver)
  assert row["original_path"] == f"{submit.s.company_id}/sie-jobs/{sha(data)}.se"
  assert (row["original_sha256"], row["original_mime"], row["original_size"]) == (sha(data), "text/plain", len(data))
  assert (row["source_meta"]["via"], row["source_meta"]["original_format"]) == ("mcp", "provided_text")


async def test_a_provider_migration_has_the_source_migration(submit: Submitter) -> None:
  fetched_by = {"type": "user", "user_id": str(submit.s.user_id), "label": "provider-migration"}
  job = await submit_file(submit, None, "provider_migration", {"source": "migration", "via": "provider_migration", "fetchedBy": fetched_by})
  [row] = await arrivals(submit)
  assert (row["source"], row["source_ref"]) == ("migration", str(job["id"]))
  assert (row["source_meta"]["kind"], row["source_meta"]["via"]) == ("sie", "provider_migration")


async def test_an_identical_retry_finds_the_arrival_already_there(submit: Submitter) -> None:
  first = await submit_file(submit)
  recorded = await arrivals(submit)
  assert (await submit_file(submit))["id"] == first["id"]
  assert await arrivals(submit) == recorded
  assert len(recorded) == 1


async def test_the_import_is_admitted_when_the_arrival_cannot_be_recorded(submit: Submitter, monkeypatch: pytest.MonkeyPatch) -> None:
  async def broken(*_args: Any) -> None:
    raise RuntimeError('relation "arrivals" does not exist')

  monkeypatch.setattr(arrival, "record_arrival", broken)
  assert (await submit_file(submit))["job_state"] == "queued"
  assert await arrivals(submit) == []


async def test_a_refused_job_records_nothing(submit: Submitter) -> None:
  await submit.session.execute(
    text("""INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_period_id, fiscal_year_start, fiscal_year_end)
            VALUES (:c, :u, 'before.se', 'before', 4, 'completed', :p, '2026-01-01', '2026-12-31')"""),
    {"c": submit.s.company_id, "u": submit.s.user_id, "p": submit.s.fiscal_period_id},
  )
  with pytest.raises(SIEJobDatabaseError) as refused:
    await submit_file(submit)
  assert refused.value.code == "SIE_IMPORT_PERIOD_ALREADY_IMPORTED"
  assert await arrivals(submit) == []
