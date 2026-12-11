"""Port of tests/pg/vendor-logos.pg.test.ts (migration 20261017124500): vendor_logos, the fleet-wide cache of vendor
icons, read and written by the server, and its domain and found-row CHECKs.

Dropped under PLAN 4.1 step 4 (no RLS, no `anon` or `authenticated` role; the API is the only database client):
"is invisible and unwritable to a signed-in member" and "is invisible and unwritable to anon", both of which asserted
the 42501 of missing grants. The table is not CompanyScoped (its domain list is the union of every customer's vendors)
and no route reads or writes it for a member; the service role's case is the server's session.
"""

import pytest
from api.tests.fixtures.pg import refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SHA = "a" * 64


class TestVendorLogos:
  async def test_is_read_and_written_by_the_server(self, session: AsyncSession) -> None:
    await session.execute(text("INSERT INTO vendor_logos (domain) VALUES ('pgtest-svc.se')"))
    await session.execute(text("UPDATE vendor_logos SET status = 'missing', attempts = 0 WHERE domain = 'pgtest-svc.se'"))
    assert await scalar(session, "SELECT status FROM vendor_logos WHERE domain = 'pgtest-svc.se'") == "missing"

  async def test_refuses_a_domain_that_is_not_a_lower_case_host_and_a_found_row_without_its_hashed_file(self, session: AsyncSession) -> None:
    for domain in ("WWW.Example.SE", "localhost"):
      async with refused(session, "check constraint") as bad:
        await session.execute(text("INSERT INTO vendor_logos (domain) VALUES (:d)"), {"d": domain})
      assert bad.constraint == "vendor_logos_domain_check"
    async with refused(session, "vendor_logos_found_has_file"):
      await session.execute(text("INSERT INTO vendor_logos (domain, status) VALUES ('pgtest-hallon.se', 'found')"))
    async with refused(session, "check constraint"):
      await session.execute(
        text("""
          INSERT INTO vendor_logos (domain, status, storage_path, source, sha256)
          VALUES ('pgtest-hallon.se', 'found', 'vendor-icons/hallon.se.png', 'icon', :sha)
        """),
        {"sha": SHA},
      )
