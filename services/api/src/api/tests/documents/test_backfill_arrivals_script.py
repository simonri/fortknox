"""documents.script.02: scripts/backfill-arrivals.ts as `api.cli documents backfill-arrivals`.

Accounted had no tests of the script (0 cases); the planner it drives is pinned by test_arrivals_backfill.py. These
cases run the paging, the reads and the writes on real Postgres, and the flag refusals through the command.
"""

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.cli import documents as cli
from api.cli.documents import app, run_backfill
from api.tests.documents.conftest import insert_doc, rows, seed
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner


async def insert_item(session: AsyncSession, seeded: Seeded, **columns: Any) -> UUID:
  item: dict[str, Any] = {"company_id": seeded.company_id, "user_id": seeded.user_id, **columns}
  for key in ("raw_email_payload", "channel_context"):
    if key in item:
      item[key] = json.dumps(item[key])
  values = ", ".join(f"CAST(:{k} AS jsonb)" if k in ("raw_email_payload", "channel_context") else f":{k}" for k in item)
  return (await session.execute(text(f"INSERT INTO invoice_inbox_items ({', '.join(item)}) VALUES ({values}) RETURNING id"), item)).scalar_one()


async def insert_whatsapp(session: AsyncSession) -> UUID:
  message_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO whatsapp_messages (id, direction, wamid, message_type, body_text, raw_payload, processing_status)
      VALUES (:id, 'inbound', :wamid, 'image', 'kvitto', '{"timestamp": "1790000000"}'::jsonb, 'done')
    """),
    {"id": message_id, "wamid": f"wamid.{message_id}"},
  )
  return message_id


async def seed_inbox(session: AsyncSession, seeded: Seeded) -> dict[str, Any]:
  """One delivery per source, a mail split across two items, and an email without its Resend id (skipped)."""
  mail_doc = await insert_doc(session, seeded)
  await insert_item(session, seeded, source="email", document_id=mail_doc, resend_email_id="em_1", resend_attachment_id="att_1")
  await insert_item(session, seeded, source="email", resend_email_id="em_1", email_subject="Faktura 1001")
  await insert_item(session, seeded, source="email")
  message_id = await insert_whatsapp(session)
  await insert_item(session, seeded, source="whatsapp", whatsapp_message_id=message_id, channel_context={"caption": "lunch"})
  upload_doc = await insert_doc(session, seeded, upload_source="api")
  await insert_item(session, seeded, source="upload", document_id=upload_doc)
  xml_doc = await insert_doc(session, seeded, mime_type="application/xml")
  await insert_item(
    session, seeded, source="peppol", document_id=xml_doc, channel_context={"peppol_document_id": "pp_1", "peppol_xml_document_id": str(xml_doc)}
  )
  await insert_item(session, seeded, source="mail_hunt", channel_context={"mail_message_id": "gm_1", "mail_subject": "Kvitto"})
  return {"upload_doc": upload_doc, "xml_doc": xml_doc, "message_id": message_id}


async def no_checkpoint() -> None:
  return None


class Run:
  def __init__(self) -> None:
    self.out: list[str] = []
    self.err: list[str] = []

  async def __call__(self, session: AsyncSession, **kwargs: Any) -> int:
    options: dict[str, Any] = {"apply": False, "company": None, "limit": float("inf"), **kwargs}
    return await run_backfill(session, log=self.out.append, err=self.err.append, checkpoint=no_checkpoint, **options)


async def arrivals(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  return await rows(session, "SELECT * FROM arrivals WHERE company_id = :c ORDER BY source, source_ref", c=company_id)


@pytest.mark.asyncio
class TestRunBackfill:
  async def test_dry_run_counts_the_deliveries_and_writes_nothing(self, session: AsyncSession) -> None:
    seeded = await seed(session)
    await seed_inbox(session, seeded)
    run = Run()
    assert await run(session, company=str(seeded.company_id)) == 0
    assert await arrivals(session, seeded.company_id) == []
    assert run.out[0] == "  read 7 inbox items, 5 deliveries so far"
    summary = run.out[run.out.index("Summary") :]
    assert summary == [
      "Summary",
      "  inbox items read      : 7",
      "  deliveries (arrivals) : 5",
      "    intake_email        : 1",
      "    mailbox             : 1",
      "    mcp                 : 1",
      "    peppol              : 1",
      "    whatsapp            : 1",
      "  with an original      : 2",
      "  outputs to link       : 9",
      "  items skipped         : 1",
      "    email_without_resend_id     : 1",
      "  DRY RUN: nothing was written. Re-run with --apply to record.",
    ]

  async def test_apply_records_one_arrival_per_delivery_and_links_its_outputs(self, session: AsyncSession) -> None:
    seeded = await seed(session)
    ids = await seed_inbox(session, seeded)
    run = Run()
    assert await run(session, apply=True, company=str(seeded.company_id)) == 0
    assert run.err == []
    recorded = await arrivals(session, seeded.company_id)
    assert [(a["source"], a["source_ref"]) for a in recorded] == [
      ("intake_email", "em_1"),
      ("mailbox", "gm_1"),
      ("mcp", str(ids["upload_doc"])),
      ("peppol", "pp_1"),
      ("whatsapp", f"wamid.{ids['message_id']}"),
    ]
    by_source = {a["source"]: a for a in recorded}
    assert by_source["mcp"]["original_path"] == f"documents/{seeded.company_id}/{ids['upload_doc']}.pdf"
    assert by_source["mcp"]["source_meta"]["document_id"] == str(ids["upload_doc"])
    assert by_source["peppol"]["source_meta"]["xml_document_id"] == str(ids["xml_doc"])
    assert by_source["whatsapp"]["message_text"] == "lunch"
    assert by_source["whatsapp"]["source_meta"]["whatsapp_message_id"] == str(ids["message_id"])
    assert by_source["mailbox"]["subject"] == "Kvitto"
    outputs = await rows(session, "SELECT * FROM arrival_outputs WHERE company_id = :c", c=seeded.company_id)
    assert len(outputs) == 9
    assert run.out[-3:] == ["  arrivals created      : 5", "  already recorded      : 0", "  failed                : 0"]

  async def test_a_second_apply_adds_nothing_twice(self, session: AsyncSession) -> None:
    seeded = await seed(session)
    await seed_inbox(session, seeded)
    await Run()(session, apply=True, company=str(seeded.company_id))
    again = Run()
    assert await again(session, apply=True, company=str(seeded.company_id)) == 0
    assert len(await arrivals(session, seeded.company_id)) == 5
    assert len(await rows(session, "SELECT * FROM arrival_outputs WHERE company_id = :c", c=seeded.company_id)) == 9
    assert again.out[-3:] == ["  arrivals created      : 0", "  already recorded      : 5", "  failed                : 0"]

  async def test_a_delivery_split_across_two_pages_counts_once_and_links_every_output(self, session: AsyncSession) -> None:
    seeded = await seed(session)
    first = await insert_item(session, seeded, id=UUID("00000000-0000-4000-8000-000000000001"), source="email", resend_email_id="em_9")
    second = await insert_item(session, seeded, id=UUID("00000000-0000-4000-8000-000000000002"), source="email", resend_email_id="em_9")
    run = Run()
    assert await run(session, apply=True, company=str(seeded.company_id), page_size=1) == 0
    assert run.out[:2] == ["  read 1 inbox items, 1 deliveries so far", "  read 2 inbox items, 1 deliveries so far"]
    assert "  deliveries (arrivals) : 1" in run.out
    assert run.out[-3:] == ["  arrivals created      : 1", "  already recorded      : 1", "  failed                : 0"]
    linked = await rows(session, "SELECT output_id FROM arrival_outputs WHERE company_id = :c ORDER BY output_id", c=seeded.company_id)
    assert [r["output_id"] for r in linked] == [first, second]

  async def test_limit_stops_after_n_items(self, session: AsyncSession) -> None:
    seeded = await seed(session)
    await seed_inbox(session, seeded)
    run = Run()
    assert await run(session, company=str(seeded.company_id), limit=3, page_size=2) == 0
    assert run.out[0].startswith("  read 2 inbox items, ")
    assert run.out[1].startswith("  read 3 inbox items, ")
    assert "  inbox items read      : 3" in run.out

  async def test_company_filter_reads_only_that_company(self, session: AsyncSession) -> None:
    seeded = await seed(session)
    other = await seed(session, name="Annat AB", org_number="559000-0001")
    await insert_item(session, seeded, source="email", resend_email_id="em_a")
    await insert_item(session, other, source="email", resend_email_id="em_b")
    run = Run()
    await run(session, apply=True, company=str(other.company_id))
    assert await arrivals(session, seeded.company_id) == []
    assert [a["source_ref"] for a in await arrivals(session, other.company_id)] == ["em_b"]

  async def test_a_failed_arrival_is_reported_and_the_exit_code_is_one(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await seed(session)
    await insert_item(session, seeded, source="email", resend_email_id="em_x")

    async def refuse(_session: AsyncSession, _input: Any) -> None:
      return None

    monkeypatch.setattr("api.documents.arrivals.record_arrival", refuse)
    run = Run()
    assert await run(session, apply=True, company=str(seeded.company_id)) == 1
    assert run.err == [f"  failed: {seeded.company_id}|intake_email|em_x"]
    assert run.out[-1] == "  failed                : 1"


runner = CliRunner()


class TestBackfillArrivalsCommand:
  @pytest.mark.parametrize(
    ("args", "message"),
    [
      ([], "Refusing to run without an explicit --env <file>. Example: --env .env.staging.local"),
      (["--env", ".env.local"], "REFUSING: .env.local points at the production database."),
      (["--env", "./sub/../.ENV.local"], "REFUSING: .env.local points at the production database."),
      (["--env", ".env.staging", "--limit", "0"], "--limit must be a positive integer."),
      (["--env", ".env.staging", "--limit", "abc"], "--limit must be a positive integer."),
      (["--env", ".env.staging", "--company", "acme"], "--company must be a UUID."),
    ],
  )
  def test_refuses_the_run(self, args: list[str], message: str) -> None:
    result = runner.invoke(app, ["backfill-arrivals", *args])
    assert result.exit_code == 1
    assert result.output.startswith(message)

  def test_a_missing_settings_file_is_refused(self, tmp_path: Path) -> None:
    result = runner.invoke(app, ["backfill-arrivals", "--env", str(tmp_path / ".env.staging")])
    assert result.exit_code == 1
    assert "Cannot read settings file" in result.output

  def test_limit_parses_as_parse_int(self) -> None:
    assert cli.parse_limit("12abc") == 12
    assert cli.parse_limit(None) == float("inf")
    assert cli.options_error(env=".env.staging", limit_raw="1.5", company=None) is None

  def test_apply_aborts_unless_the_database_is_typed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env.staging"
    env.write_text("FORTKNOX_POSTGRES_DB=staging_db\n")
    monkeypatch.setattr(cli, "_ask", lambda _prompt: "wrong")

    def never(*_args: Any, **_kwargs: Any) -> int:
      raise AssertionError("ran after an aborted confirmation")

    monkeypatch.setattr(cli, "_main", never)
    result = runner.invoke(app, ["backfill-arrivals", "--env", str(env), "--apply"])
    assert result.exit_code == 1
    assert "mode            : APPLY (records arrivals)" in result.output
    assert "Aborted." in result.output
