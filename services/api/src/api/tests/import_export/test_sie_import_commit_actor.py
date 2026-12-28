"""Who an SIE import's verifikat record as committer (port of src/lib/import/__tests__/sie-import-commit-actor.test.ts): the
actor that submitted the job, sealed into its manifest, since the worker that writes them often runs under a cron. The
database half is tests/bookkeeping/test_pg_sie_import_commit_actor.py."""

from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.settings import settings
from api.sie import service
from api.sie.import_jobs import sie_import_commit_actor
from api.tests.fixtures.pg import seed_company
from api.tests.import_export.sie_files import mapping
from sqlalchemy.ext.asyncio import AsyncSession

FILE = '#FLAGGA 0\n#SIETYP 4\n#FNAMN "Example AB"\n#RAR 0 20260101 20261231\n#VER "" "" 20260201 "Sale"\n{\n#TRANS 1930 {} 100\n#TRANS 3001 {} -100\n}'
OPTIONS = {"filename": "ledger.se", "createFiscalPeriod": False, "importOpeningBalances": False, "importTransactions": True}


class TestLabel:
  def test_names_a_key_or_an_oauth_client(self) -> None:
    claude = sie_import_commit_actor(CommitActor("mcp_oauth", "Claude (Anthropic)"))
    assert claude == {"type": "mcp_oauth", "label": "SIE import: Claude (Anthropic)"}
    assert sie_import_commit_actor(CommitActor("api_key", "Byrånyckel")) == {"type": "api_key", "label": "SIE import: Byrånyckel"}

  def test_a_signed_in_users_import(self) -> None:
    assert sie_import_commit_actor(CommitActor("user")) == {"type": "user", "label": "SIE import"}

  def test_a_provider_migration(self) -> None:
    assert sie_import_commit_actor(CommitActor("user"), "provider_migration") == {"type": "user", "label": "Provider migration (SIE import)"}

  def test_nothing_outside_an_actor_scope(self) -> None:
    assert sie_import_commit_actor(None) is None


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.sie.service.parse_sie_file")
class TestManifest:
  @staticmethod
  async def submitted(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, actor: CommitActor | None, **source: Any) -> dict[str, Any]:
    """The manifest the job is started with."""
    monkeypatch.setattr(settings, "SIE_IMPORT_JOBS", "true")
    s = await seed_company(session)
    started: list[dict[str, Any]] = []

    async def start(_session: Any, _company: Any, _actor: Any, _period: Any, _filename: Any, _hash: Any, manifest: dict[str, Any], *_rest: Any) -> Any:
      started.append(manifest)
      return {"id": str(uuid4()), "job_state": "queued"}

    monkeypatch.setattr(service, "start_sie_import_job", start)

    async def submit() -> Any:
      mappings = [mapping("1930", "1930"), mapping("3001", "3001")]
      return await service.submit_sie_job(session, s.company_id, s.user_id, FILE, mappings, dict(OPTIONS), **source)

    job = await (submit() if actor is None else run_with_actor(actor, submit))
    assert job["job_state"] == "queued"
    return started[0]

  async def test_the_actor_is_sealed_beside_the_input(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # So a retry by somebody else is still the same import.
    manifest = await self.submitted(session, monkeypatch, CommitActor("mcp_oauth", "ChatGPT (OpenAI)"))
    assert manifest["commit_actor"] == {"type": "mcp_oauth", "label": "SIE import: ChatGPT (OpenAI)"}
    assert "commit_actor" not in manifest["input"]
    assert "commit_actor" not in manifest["input"]["options"]

  async def test_a_provider_migration_is_labelled(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = await self.submitted(session, monkeypatch, CommitActor("user"), source="provider_migration")
    assert manifest["commit_actor"] == {"type": "user", "label": "Provider migration (SIE import)"}

  async def test_none_is_left_out(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "commit_actor" not in await self.submitted(session, monkeypatch, None)
