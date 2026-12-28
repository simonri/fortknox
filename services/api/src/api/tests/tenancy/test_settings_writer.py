"""Port of src/lib/company/__tests__/settings-writer.test.ts (api.companies.settings_writer), against real Postgres.

company_settings is an owner's or admin's table at every door, and a door that wrote nothing says so. The TS faked the
policy; here the membership and the settings row are real rows.

The hand-writer ratchet scans the Python tree: Fortknox's list differs from Accounted's because its SQL RPCs that
advanced the number counters (invoices, quotes, delivery notes, sales orders, articles) and the legal-form correction
are Python services here, and the sandbox seed, the salary settings route and the automatic reminders are not ported
yet (their owners add themselves when they land).
"""

import os
import re
from pathlib import Path
from typing import Any

import pytest
from api.companies.settings_writer import require_settings_admin, write_company_settings
from api.models.user import User
from api.tests.fixtures.pg import insert_user
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession


async def company_with_settings(session: AsyncSession, user: User, role: str | None, *, row: bool = True) -> Any:
  """A company whose settings row exists (unless row=False), with `user` in `role` (no membership for None)."""
  owner = user.id if role is not None else await insert_user(session)
  company = await make_company(session, owner, role=role or "owner", active=False)
  if row:
    await session.execute(text("INSERT INTO company_settings (company_id) VALUES (:c)"), {"c": company})
  return company


async def logo_url(session: AsyncSession, company: Any) -> Any:
  return (await session.execute(text("SELECT logo_url FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one_or_none()


@pytest.mark.asyncio
class TestWriteCompanySettings:
  @pytest.mark.parametrize("role", ["owner", "admin"])
  async def test_writes_for_an_owner_or_admin_and_answers_the_row(self, session: AsyncSession, user: User, role: str) -> None:
    company = await company_with_settings(session, user, role)
    outcome = await write_company_settings(session, user.id, company, {"logo_url": "x"})
    assert outcome.ok is True
    assert outcome.data is not None
    assert (outcome.data["company_id"], outcome.data["logo_url"]) == (company, "x")
    assert await logo_url(session, company) == "x"

  @pytest.mark.parametrize("role", ["member", "viewer", "invoicer", None])
  async def test_refuses_without_touching_the_row(self, session: AsyncSession, user: User, role: str | None) -> None:
    company = await company_with_settings(session, user, role)
    outcome = await write_company_settings(session, user.id, company, {"logo_url": "x"})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "FORBIDDEN", {"required_roles": ["owner", "admin"]})
    assert await logo_url(session, company) is None

  async def test_says_so_when_the_write_matched_no_row_instead_of_reporting_a_save(self, session: AsyncSession, user: User) -> None:
    company = await company_with_settings(session, user, "owner", row=False)
    outcome = await write_company_settings(session, user.id, company, {"logo_url": "x"})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "NOT_FOUND", {"resource": "company_settings"})

  async def test_hands_a_database_failure_to_the_door(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await company_with_settings(session, user, "owner")
    failure = OperationalError("UPDATE", {}, Exception("boom"))
    execute = session.execute

    async def failing_write(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if str(statement).lstrip().upper().startswith("UPDATE"):
        raise failure
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", failing_write)
    outcome = await write_company_settings(session, user.id, company, {"logo_url": "x"})
    assert (outcome.ok, outcome.code, outcome.error) == (False, "UNKNOWN_ERROR", failure)


@pytest.mark.asyncio
class TestRequireSettingsAdmin:
  async def test_lets_an_owner_through_and_refuses_a_member_with_the_same_answer_as_the_write(self, session: AsyncSession, user: User) -> None:
    assert await require_settings_admin(session, user.id, await company_with_settings(session, user, "owner")) is None
    refused = await require_settings_admin(session, user.id, await company_with_settings(session, user, "member"))
    assert refused is not None
    assert (refused.ok, refused.code) == (False, "FORBIDDEN")


# Every module that writes company_settings by hand, each with why it does not go through write_company_settings. A
# new door belongs on the writer, not on this list.
HAND_WRITERS: dict[str, str] = {
  "companies/settings_writer.py": "the writer",
  "companies/settings_service.py": "the settings save: gates itself, admin_verified from require_admin on the session door",
  "companies/create_company.py": "the row is born with the company, before there is a role to ask (and goes with it when creation fails)",
  "companies/registered_office.py": (
    "fills a missing säte from the register for the owner-or-admin route, guarded on the empty value it read; answers not_saved when no row changed"
  ),
  "companies/entity_type_change.py": "the correct_company_entity_type RPC: writes the form on both copies behind its owner-only gate, books empty",
  "invoices/numbering.py": "the invoice, quote and delivery-note number RPCs: advance their counters under the row lock",
  "sales_orders/numbering.py": "the sales-order number RPC: advances its counter under the row lock",
  "skatteverket/skattekonto_account.py": "derives a missing value from the books, no person asking",
  "articles/service.py": "the generate_article_number RPC: advances its counter under the row lock",
  "migration_providers/company_reset.py": "the reset_company_for_migration RPC: the replacement company's row is born as a copy of the source's, owner only",
  "sie/job_rpc.py": "the apply_sie_import_metadata RPC: turns dimensions on when an import job of the company books the file's dimension values",
}

_API = Path(__file__).resolve().parents[2]
_RAW_WRITE = re.compile(r"\b(?:UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+(?:public\.)?company_settings\b")
_TABLE = re.compile(r"\bCompanySettings\b|table\(\s*\"company_settings\"")
# A write naming another model is not one: a repository may read the settings beside a table it writes.
_CORE_WRITE = re.compile(r"\b(?:update|insert|delete)\((?!(?!CompanySettings\b)[A-Z]\w*)")


def _hand_writers() -> list[str]:
  found: list[str] = []
  for root, dirs, files in os.walk(_API):
    dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__")]
    for name in files:
      if not name.endswith(".py"):
        continue
      path = Path(root) / name
      source = path.read_text(encoding="utf-8")
      if _RAW_WRITE.search(source) or (_TABLE.search(source) and _CORE_WRITE.search(source)):
        found.append(path.relative_to(_API).as_posix())
  return sorted(found)


class TestTheHandWritersOfCompanySettings:
  def test_are_the_ones_named_here_and_no_others(self) -> None:
    assert _hand_writers() == sorted(HAND_WRITERS)
