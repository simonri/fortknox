"""Port of src/lib/modules/__tests__/packages-off.test.ts at the f55bc8614 pin (7 cases, 7 ported).

The TS answered each table from a Supabase mock; here the rows live in the test database. The mock's table record is a
spy on session.execute that keeps the SQL and parameters each read ran, and a table's `{error}` (or a throwing client)
is that read raising.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent import service as agent_service
from api.common.port_stub import PortStub
from api.companies.modules import obligations
from api.companies.modules.packages_off import read_packages_off
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-17"


@dataclass
class Reads:
  calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

  def tables(self) -> list[str]:
    return [t for sql, _ in self.calls for t in re.findall(r"\bFROM\s+([a-z_]+)", sql)]


@pytest.fixture(autouse=True)
def failed_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
  """A probe that fails counts as open, so a package left out of the set could be a crash: no probe may fail."""
  failed: list[str] = []
  real = obligations._failed_open

  def record(code: Any, company_id: str, message: str | None) -> bool:
    failed.append(code)
    return real(code, company_id, message)

  monkeypatch.setattr(obligations, "_failed_open", record)
  yield failed
  assert failed == [], f"probes failed open: {failed}"


@pytest_asyncio.fixture(autouse=True)
async def empty_inbox_while_stubbed(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """countInboxDocuments is the agent's, still a PortStub: an empty inbox, as the TS's empty mock answered."""
  try:
    await agent_service.count_inbox_documents(session, uuid4())
  except PortStub:

    async def count_inbox_documents(session: AsyncSession, company_id: UUID | str) -> int:
      return 0

    monkeypatch.setattr(agent_service, "count_inbox_documents", count_inbox_documents)


@pytest.fixture
def reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[Reads]:
  recorded = Reads()
  real_execute = session.execute

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    recorded.calls.append((str(statement), dict(params or {})))
    return await real_execute(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)
  yield recorded


def failing(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, table: str) -> None:
  real_execute = session.execute

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if re.search(rf"\bFROM\s+{table}\b", str(statement)):
      raise OperationalError("SELECT", {}, Exception("down"))
    return await real_execute(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


async def company(session: AsyncSession, *, choices: dict[str, bool] | None = None, profile: tuple[str, int] | None = None) -> UUID:
  seeded = await seed_company(session)
  await session.execute(text("DELETE FROM company_capability_config WHERE company_id = :c"), {"c": seeded.company_id})
  for package_id, enabled in (choices or {}).items():
    await session.execute(
      text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, :e)"),
      {"c": seeded.company_id, "k": f"package:{package_id}", "e": enabled},
    )
  if profile is not None:
    await session.execute(
      text("UPDATE companies SET profile_id = :p, profile_version = :v WHERE id = :c"),
      {"c": seeded.company_id, "p": profile[0], "v": profile[1]},
    )
  return seeded.company_id


async def open_rot_rut_request(session: AsyncSession, company_id: UUID) -> None:
  user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": company_id})).scalar_one()
  await session.execute(
    text(
      """
        INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
        VALUES (:id, :c, :u, 'rot', 'ROT 2026-09', 'submitted', 3000, 'rot.xml')
      """
    ),
    {"id": uuid4(), "c": company_id, "u": user_id},
  )


@pytest.mark.asyncio
class TestReadPackagesOff:
  async def test_reads_the_switches_and_the_profile_once_and_probes_nothing_for_a_company_with_every_package_on(
    self, session: AsyncSession, reads: Reads
  ) -> None:
    company_id = await company(session)
    reads.calls.clear()
    off = await read_packages_off(session, company_id, ["customer-invoices", "supplier-invoices-and-payments"], today=TODAY)
    assert off is not None and list(off) == []
    assert sorted(reads.tables()) == ["companies", "company_capability_config"]
    [(_, params)] = [c for c in reads.calls if "company_capability_config" in c[0]]
    assert params == {"c": str(company_id), "keys": ["package:customer-invoices", "package:supplier-invoices-and-payments"]}

  async def test_counts_a_package_the_company_switched_off_with_nothing_open(self, session: AsyncSession, reads: Reads) -> None:
    company_id = await company(session, choices={"customer-invoices": False})
    reads.calls.clear()
    off = await read_packages_off(session, company_id, ["customer-invoices", "supplier-invoices-and-payments"], today=TODAY)
    assert off is not None and list(off) == ["customer-invoices"]
    # Only the switched-off package is probed.
    assert "rot_rut_payout_requests" in reads.tables()
    assert "supplier_invoices" not in reads.tables()

  async def test_leaves_out_a_switched_off_package_that_is_winding_down_an_open_rot_rut_begaran_keeps_kundfakturor_running(self, session: AsyncSession) -> None:
    company_id = await company(session, choices={"customer-invoices": False})
    await open_rot_rut_request(session, company_id)
    off = await read_packages_off(session, company_id, ["customer-invoices"], today=TODAY)
    assert off is not None and list(off) == []

  async def test_applies_the_profile_and_the_company_choice_over_it(self, session: AsyncSession) -> None:
    by_profile = await company(session, profile=("sole-trader", 1))
    off = await read_packages_off(session, by_profile, ["customer-invoices", "supplier-invoices-and-payments"], today=TODAY)
    assert off is not None and list(off) == ["supplier-invoices-and-payments"]

    switched_back_on = await company(session, choices={"supplier-invoices-and-payments": True}, profile=("sole-trader", 1))
    off = await read_packages_off(session, switched_back_on, ["supplier-invoices-and-payments"], today=TODAY)
    assert off is not None and list(off) == []

  async def test_answers_none_when_the_switch_read_fails_or_throws_so_the_caller_runs_everything(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await company(session, choices={"customer-invoices": False})
    with monkeypatch.context() as m:
      failing(session, m, "company_capability_config")
      assert await read_packages_off(session, company_id, ["customer-invoices"], today=TODAY) is None
    # The TS's throwing client: the read raises a non-database error.
    with monkeypatch.context() as m:
      real_execute = session.execute

      async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        if "company_capability_config" in str(statement):
          raise ConnectionResetError("connection reset")
        return await real_execute(statement, *args, **kwargs)

      m.setattr(session, "execute", execute)
      assert await read_packages_off(session, company_id, ["customer-invoices"], today=TODAY) is None
    # The caller's transaction is still usable.
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_reads_a_failed_profile_as_standard_only_the_companys_own_choices_count(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await company(session, choices={"customer-invoices": False}, profile=("sole-trader", 1))
    failing(session, monkeypatch, "companies")
    off = await read_packages_off(session, company_id, ["customer-invoices", "supplier-invoices-and-payments"], today=TODAY)
    assert off is not None and list(off) == ["customer-invoices"]

  async def test_never_counts_bokforing_and_reads_nothing_when_no_switchable_package_is_asked_about(self, session: AsyncSession, reads: Reads) -> None:
    company_id = uuid4()
    off = await read_packages_off(session, company_id, ["bookkeeping"], today=TODAY)
    assert off is not None and list(off) == []
    off = await read_packages_off(session, company_id, [], today=TODAY)
    assert off is not None and list(off) == []
    assert reads.tables() == []
