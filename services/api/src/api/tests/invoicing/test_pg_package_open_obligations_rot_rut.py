"""Port of tests/pg/package-open-obligations-rot-rut.pg.test.ts: a ROT/RUT begäran whose payout is not booked yet keeps
Kundfakturor open (5 cases, 5 ported).

package_open_obligations, package_usage and set_company_package_choice are python_service RPCs still stubbed in their
owner modules. The first two cases therefore ask both the obligation probe, which runs today, and the stub (needs_stub);
the second case's package_usage half is a needs_stub test of its own, and the cases that switch
Kundfakturor off run over the stored choice today and over the RPC once it is in (needs_stub).
The TS's PostgREST shim check has no counterpart: the reads go through the session.
"""

from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import pytest
from api.agent.service import package_open_obligations, package_usage
from api.companies.modules.capabilities import load_company_capabilities
from api.companies.modules.obligations import probe_package_obligations
from api.companies.modules.packages import PackageId
from api.companies.modules.packages_off import read_packages_off
from api.companies.package_choice import set_company_package_choice
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OPEN = ["open_rot_rut_payout_requests"]
PACKAGES: tuple[PackageId, ...] = ("customer-invoices", "supplier-invoices-and-payments")

ReadOpen = Callable[[AsyncSession, UUID, str], Awaitable[list[str]]]
SwitchOff = Callable[[AsyncSession, Seeded], Awaitable[None]]


async def insert_request(session: AsyncSession, s: Seeded, status: str) -> UUID:
  request_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
      VALUES (:id, :c, :u, 'rot', 'BEGARAN 1', :status, 6750, 'rot-begaran.xml')
    """),
    {"id": request_id, "c": s.company_id, "u": s.user_id, "status": status},
  )
  return request_id


async def link_payout_voucher(session: AsyncSession, s: Seeded, request_id: UUID) -> None:
  voucher_id = await insert_draft_journal_entry(session, s, source_type="rot_rut_payout", source_id=request_id)
  await session.execute(
    text("UPDATE rot_rut_payout_requests SET settlement_journal_entry_id = :v WHERE id = :id"),
    {"v": voucher_id, "id": request_id},
  )


async def customer_invoices(session: AsyncSession, s: Seeded) -> dict[str, object]:
  capabilities = await load_company_capabilities(session, s.company_id)
  assert capabilities is not None
  return next(dict(p) for p in capabilities["packages"] if p["id"] == "customer-invoices")


async def _probe(session: AsyncSession, company_id: UUID, package_id: str) -> list[str]:
  return list(await probe_package_obligations(session, company_id, package_id))  # type: ignore[arg-type]


async def _switch_stored(session: AsyncSession, s: Seeded) -> None:
  await session.execute(
    text("""
      INSERT INTO company_capability_config (company_id, capability_key, enabled, source, decided_by)
      VALUES (:c, 'package:customer-invoices', false, 'company', :u)
    """),
    {"c": s.company_id, "u": s.user_id},
  )


async def _switch_rpc(session: AsyncSession, s: Seeded) -> None:
  result = await set_company_package_choice(session, s.company_id, "customer-invoices", False, "company", s.user_id)
  assert (result["ok"], result["enabled"]) == (True, False)


@pytest.fixture(
  params=[
    pytest.param(_probe, id="probe"),
    pytest.param(package_open_obligations, id="rpc", marks=pytest.mark.needs_stub("api.agent.service.package_open_obligations")),
  ]
)
def read_open(request: pytest.FixtureRequest) -> ReadOpen:
  return request.param


@pytest.fixture(
  params=[
    pytest.param(_switch_stored, id="stored"),
    pytest.param(_switch_rpc, id="rpc", marks=pytest.mark.needs_stub("api.companies.package_choice.set_company_package_choice")),
  ]
)
def switch_off(request: pytest.FixtureRequest) -> SwitchOff:
  return request.param


class TestPackageOpenObligations:
  async def test_names_a_begaran_in_every_open_status_and_not_one_that_is_rejected_or_cancelled(self, session: AsyncSession, read_open: ReadOpen) -> None:
    for status in ("generated", "submitted", "paid", "partially_paid"):
      s = await seed_company(session)
      await insert_request(session, s, status)
      assert await read_open(session, s.company_id, "customer-invoices") == OPEN, status
      # Only Kundfakturor owns it.
      assert await read_open(session, s.company_id, "supplier-invoices-and-payments") == [], status
    for status in ("rejected", "cancelled"):
      s = await seed_company(session)
      await insert_request(session, s, status)
      assert await read_open(session, s.company_id, "customer-invoices") == [], status

  async def test_stops_naming_it_once_the_payout_is_booked(self, session: AsyncSession, read_open: ReadOpen) -> None:
    s = await seed_company(session)
    request_id = await insert_request(session, s, "paid")
    assert await read_open(session, s.company_id, "customer-invoices") == OPEN
    await link_payout_voucher(session, s, request_id)
    assert await read_open(session, s.company_id, "customer-invoices") == []

  @pytest.mark.needs_stub("api.agent.service.package_usage")
  async def test_package_usage_carries_it_until_the_payout_is_booked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    request_id = await insert_request(session, s, "paid")

    async def usage() -> list[str]:
      since = await scalar(session, "SELECT now() - interval '6 months'")
      rows = await package_usage(session, s.company_id, since)
      return next(r["open_obligations"] for r in rows if r["package_id"] == "customer-invoices")

    assert await usage() == OPEN
    await link_payout_voucher(session, s, request_id)
    assert await usage() == []


class TestWindingDown:
  async def test_reads_winding_down_while_the_payout_is_still_to_come_and_off_once_it_is_booked(self, session: AsyncSession, switch_off: SwitchOff) -> None:
    s = await seed_company(session)
    request_id = await insert_request(session, s, "submitted")
    await switch_off(session, s)

    winding = await customer_invoices(session, s)
    assert winding["availability"] == "winding_down"
    assert winding["reasons"] == ["turned_off_by_company", "open_obligations"]
    assert winding["open_obligations"] == OPEN

    await link_payout_voucher(session, s, request_id)
    await session.execute(text("UPDATE rot_rut_payout_requests SET status = 'paid', decided_total = 6750 WHERE id = :id"), {"id": request_id})
    settled = await customer_invoices(session, s)
    assert (settled["availability"], settled["open_obligations"]) == ("off", [])

  async def test_reads_off_at_once_when_the_only_begaran_was_rejected(self, session: AsyncSession, switch_off: SwitchOff) -> None:
    s = await seed_company(session)
    await insert_request(session, s, "rejected")
    await switch_off(session, s)
    package = await customer_invoices(session, s)
    assert (package["availability"], package["open_obligations"]) == ("off", [])


class TestReadPackagesOff:
  async def test_keeps_kundfakturor_out_of_the_off_set_while_a_begaran_is_pending_and_counts_it_once_the_payout_is_booked(
    self, session: AsyncSession, switch_off: SwitchOff
  ) -> None:
    s = await seed_company(session)
    # Every package on: nothing off.
    assert await read_packages_off(session, s.company_id, PACKAGES) == frozenset()

    request_id = await insert_request(session, s, "submitted")
    await switch_off(session, s)
    # Switched off, but the payout is still to come: winding down, not off.
    assert await read_packages_off(session, s.company_id, PACKAGES) == frozenset()

    await link_payout_voucher(session, s, request_id)
    assert await read_packages_off(session, s.company_id, PACKAGES) == {"customer-invoices"}
